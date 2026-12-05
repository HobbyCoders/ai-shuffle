"""
Comprehensive tests for GitHub integration API endpoints.

This module tests all endpoints in app/api/github.py:
- GET /api/v1/projects/{project_id}/github/status
- GET /api/v1/projects/{project_id}/github/pulls
- GET /api/v1/projects/{project_id}/github/pulls/{number}
- POST /api/v1/projects/{project_id}/github/pulls
- POST /api/v1/projects/{project_id}/github/pulls/{number}/merge
- DELETE /api/v1/projects/{project_id}/github/pulls/{number}
- GET /api/v1/projects/{project_id}/github/actions
- GET /api/v1/projects/{project_id}/github/actions/{run_id}
- POST /api/v1/projects/{project_id}/github/actions/{run_id}/rerun
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from pathlib import Path
from fastapi import Request, HTTPException

from app.core.github_service import GitHubCliError, PullRequest, WorkflowRun


# =============================================================================
# Test Data Fixtures
# =============================================================================

@pytest.fixture
def sample_pull_request():
    """Sample PullRequest object for testing"""
    return PullRequest(
        number=42,
        title="Add new feature",
        body="This PR adds a great new feature",
        state="open",
        head_branch="feature/new-stuff",
        base_branch="main",
        author="testuser",
        url="https://github.com/owner/repo/pull/42",
        created_at="2024-01-01T10:00:00Z",
        updated_at="2024-01-02T15:30:00Z",
        mergeable=True
    )


@pytest.fixture
def sample_pull_request_2():
    """Second sample PullRequest for list tests"""
    return PullRequest(
        number=43,
        title="Fix bug",
        body="This PR fixes a critical bug",
        state="open",
        head_branch="fix/critical-bug",
        base_branch="main",
        author="anotheruser",
        url="https://github.com/owner/repo/pull/43",
        created_at="2024-01-02T10:00:00Z",
        updated_at="2024-01-03T15:30:00Z",
        mergeable=True
    )


@pytest.fixture
def sample_workflow_run():
    """Sample WorkflowRun object for testing"""
    return WorkflowRun(
        id=12345,
        name="CI",
        status="completed",
        conclusion="success",
        branch="main",
        event="push",
        url="https://github.com/owner/repo/actions/runs/12345",
        created_at="2024-01-01T10:00:00Z"
    )


@pytest.fixture
def sample_workflow_run_2():
    """Second sample WorkflowRun for list tests"""
    return WorkflowRun(
        id=12346,
        name="Deploy",
        status="in_progress",
        conclusion=None,
        branch="main",
        event="workflow_dispatch",
        url="https://github.com/owner/repo/actions/runs/12346",
        created_at="2024-01-02T10:00:00Z"
    )


@pytest.fixture
def mock_project_data():
    """Mock project data returned by database.get_project"""
    return {
        "id": "test-project-id",
        "name": "Test Project",
        "path": "test-project",
        "description": "A test project",
        "settings": {}
    }


# =============================================================================
# Module Import Tests
# =============================================================================


# =============================================================================
# Helper Function Tests
# =============================================================================

class TestPrToResponse:
    """Test pr_to_response helper function."""

    def test_converts_all_fields(self, sample_pull_request):
        """Test converting PullRequest to response model."""
        from app.api.github import pr_to_response

        response = pr_to_response(sample_pull_request)

        assert response.number == 42
        assert response.title == "Add new feature"
        assert response.body == "This PR adds a great new feature"
        assert response.state == "open"
        assert response.head_branch == "feature/new-stuff"
        assert response.base_branch == "main"
        assert response.author == "testuser"
        assert response.url == "https://github.com/owner/repo/pull/42"
        assert response.created_at == "2024-01-01T10:00:00Z"
        assert response.updated_at == "2024-01-02T15:30:00Z"
        assert response.mergeable is True


class TestRunToResponse:
    """Test run_to_response helper function."""

    def test_converts_all_fields(self, sample_workflow_run):
        """Test converting WorkflowRun to response model."""
        from app.api.github import run_to_response

        response = run_to_response(sample_workflow_run)

        assert response.id == 12345
        assert response.name == "CI"
        assert response.status == "completed"
        assert response.conclusion == "success"
        assert response.branch == "main"
        assert response.event == "push"
        assert response.url == "https://github.com/owner/repo/actions/runs/12345"
        assert response.created_at == "2024-01-01T10:00:00Z"


class TestCheckProjectAccess:
    """Test check_project_access helper function."""

    def test_allows_access_when_project_id_matches(self):
        """Test check_project_access allows access when project_id matches."""
        from app.api.github import check_project_access

        mock_request = MagicMock(spec=Request)

        with patch("app.api.common.get_api_user_from_request") as mock_get_user:
            mock_get_user.return_value = {"project_id": "test-project-id"}

            # Should not raise
            check_project_access(mock_request, "test-project-id")
            mock_get_user.assert_called_once_with(mock_request)

    def test_denies_access_when_project_id_differs(self):
        """Test check_project_access denies access when project_id does not match."""
        from app.api.github import check_project_access

        mock_request = MagicMock(spec=Request)

        with patch("app.api.common.get_api_user_from_request") as mock_get_user:
            mock_get_user.return_value = {"project_id": "different-project-id"}

            with pytest.raises(HTTPException) as exc_info:
                check_project_access(mock_request, "test-project-id")

            assert exc_info.value.status_code == 403
            assert "Access denied" in exc_info.value.detail

    def test_allows_access_when_no_api_user(self):
        """Test check_project_access allows access when no api_user (admin)."""
        from app.api.github import check_project_access

        mock_request = MagicMock(spec=Request)

        with patch("app.api.common.get_api_user_from_request") as mock_get_user:
            mock_get_user.return_value = None

            # Should not raise when no api_user
            check_project_access(mock_request, "test-project-id")


class TestGetProjectPath:
    """Test get_project_path helper function.

    ``get_project_path`` is now a thin wrapper around
    ``app.api.common.resolve_project_path`` and takes ``(request, project_id)``.
    Path resolution reads ``app.api.common.database`` and
    ``app.core.project_utils.settings``; access control reads
    ``app.api.common.get_api_user_from_request`` (patched to no restricted user).
    """

    def test_returns_path_for_valid_project(self, mock_project_data):
        """Test get_project_path returns correct path."""
        from app.api.github import get_project_path
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_path = Path(tmpdir)
            project_path = workspace_path / mock_project_data["path"]
            project_path.mkdir(parents=True, exist_ok=True)

            mock_request = MagicMock(spec=Request)
            with patch("app.api.common.database") as mock_db, \
                 patch("app.core.project_utils.settings") as mock_settings, \
                 patch("app.api.common.get_api_user_from_request", return_value=None):
                mock_db.get_project.return_value = mock_project_data
                mock_settings.workspace_dir = workspace_path
                mock_settings.effective_workspace_dir = workspace_path

                result = get_project_path(mock_request, "test-project-id")

                assert result == str(project_path)
                mock_db.get_project.assert_called_once_with("test-project-id")

    def test_raises_404_for_nonexistent_project(self):
        """Test get_project_path raises 404 for non-existent project."""
        from app.api.github import get_project_path

        mock_request = MagicMock(spec=Request)
        with patch("app.api.common.database") as mock_db, \
             patch("app.api.common.get_api_user_from_request", return_value=None):
            mock_db.get_project.return_value = None

            with pytest.raises(HTTPException) as exc_info:
                get_project_path(mock_request, "non-existent-project")

            assert exc_info.value.status_code == 404
            assert "Project not found" in exc_info.value.detail


class TestGetRepoForProject:
    """Test get_repo_for_project helper function."""

    @pytest.mark.asyncio
    async def test_returns_repo_when_found(self, mock_project_data):
        """Test get_repo_for_project returns repo when found."""
        from app.api.github import get_repo_for_project
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_path = Path(tmpdir)
            project_path = workspace_path / mock_project_data["path"]
            project_path.mkdir(parents=True, exist_ok=True)

            mock_request = MagicMock(spec=Request)
            with patch("app.api.common.database") as mock_db, \
                 patch("app.core.project_utils.settings") as mock_settings, \
                 patch("app.api.common.get_api_user_from_request", return_value=None), \
                 patch("app.api.github.github_service") as mock_github:
                mock_db.get_project.return_value = mock_project_data
                mock_settings.workspace_dir = workspace_path
                mock_settings.effective_workspace_dir = workspace_path
                mock_github.get_repo_from_remote.return_value = "owner/repo"

                result = await get_repo_for_project(mock_request, "test-project-id")

                assert result == "owner/repo"

    @pytest.mark.asyncio
    async def test_raises_400_when_no_remote(self, mock_project_data):
        """Test get_repo_for_project raises 400 when no GitHub remote."""
        from app.api.github import get_repo_for_project
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_path = Path(tmpdir)
            project_path = workspace_path / mock_project_data["path"]
            project_path.mkdir(parents=True, exist_ok=True)

            mock_request = MagicMock(spec=Request)
            with patch("app.api.common.database") as mock_db, \
                 patch("app.core.project_utils.settings") as mock_settings, \
                 patch("app.api.common.get_api_user_from_request", return_value=None), \
                 patch("app.api.github.github_service") as mock_github:
                mock_db.get_project.return_value = mock_project_data
                mock_settings.workspace_dir = workspace_path
                mock_settings.effective_workspace_dir = workspace_path
                mock_github.get_repo_from_remote.return_value = None

                with pytest.raises(HTTPException) as exc_info:
                    await get_repo_for_project(mock_request, "test-project-id")

                assert exc_info.value.status_code == 400
                assert "Could not determine GitHub repository" in exc_info.value.detail


class TestCheckGitHubAuth:
    """Test check_github_auth helper function."""


    @pytest.mark.asyncio
    async def test_raises_401_when_not_authenticated(self):
        """Test check_github_auth raises 401 when not authenticated."""
        from app.api.github import check_github_auth

        with patch("app.api.github.github_service") as mock_github:
            mock_github.is_authenticated.return_value = False

            with pytest.raises(HTTPException) as exc_info:
                await check_github_auth()

            assert exc_info.value.status_code == 401
            assert "not authenticated" in exc_info.value.detail


# =============================================================================
# Pydantic Model Validation Tests
# =============================================================================


# =============================================================================
# Endpoint Function Tests (Unit Tests)
# =============================================================================

class TestGetGitHubStatusEndpoint:
    """Test get_github_status endpoint function directly."""

    @pytest.mark.asyncio
    async def test_returns_status_when_authenticated_with_repo(self, mock_project_data):
        """Test status endpoint returns full status when authenticated with repo."""
        from app.api.github import get_github_status
        import tempfile

        mock_request = MagicMock(spec=Request)

        with tempfile.TemporaryDirectory() as tmpdir:
            workspace_path = Path(tmpdir)
            project_path = workspace_path / mock_project_data["path"]
            project_path.mkdir(parents=True, exist_ok=True)

            with patch("app.api.github.check_project_access"):
                with patch("app.api.github.github_service") as mock_github:
                    mock_github.is_authenticated.return_value = True
                    mock_github.get_repo_from_remote.return_value = "owner/repo"
                    mock_github.get_repo_info.return_value = {
                        "name": "repo",
                        "owner": "owner",
                        "description": "Test repo"
                    }

                    with patch("app.api.github.get_project_path") as mock_get_path:
                        mock_get_path.return_value = str(project_path)

                        result = await get_github_status(
                            request=mock_request,
                            project_id="test-project-id",
                            token="test-token"
                        )

                        assert result.authenticated is True
                        assert result.repo == "owner/repo"
                        assert result.repo_info["name"] == "repo"
                        assert result.error is None

    @pytest.mark.asyncio
    async def test_returns_status_when_not_authenticated(self):
        """Test status endpoint returns error when not authenticated."""
        from app.api.github import get_github_status

        mock_request = MagicMock(spec=Request)

        with patch("app.api.github.check_project_access"):
            with patch("app.api.github.github_service") as mock_github:
                mock_github.is_authenticated.return_value = False

                result = await get_github_status(
                    request=mock_request,
                    project_id="test-project-id",
                    token="test-token"
                )

                assert result.authenticated is False
                assert result.error == "GitHub CLI is not authenticated"


    @pytest.mark.asyncio
    async def test_handles_exception_gracefully(self):
        """Test status endpoint handles exceptions gracefully."""
        from app.api.github import get_github_status

        mock_request = MagicMock(spec=Request)

        with patch("app.api.github.check_project_access"):
            with patch("app.api.github.github_service") as mock_github:
                mock_github.is_authenticated.return_value = True

                with patch("app.api.github.get_project_path") as mock_get_path:
                    mock_get_path.side_effect = Exception("Network error")

                    result = await get_github_status(
                        request=mock_request,
                        project_id="test-project-id",
                        token="test-token"
                    )

                    assert result.authenticated is True
                    assert "Network error" in result.error


class TestListPullRequestsEndpoint:
    """Test list_pull_requests endpoint function directly."""

    @pytest.mark.asyncio
    async def test_returns_list_of_prs(self, sample_pull_request, sample_pull_request_2):
        """Test list PRs returns a list of pull requests."""
        from app.api.github import list_pull_requests

        mock_request = MagicMock(spec=Request)

        with patch("app.api.github.check_project_access"):
            with patch("app.api.github.check_github_auth"):
                with patch("app.api.github.get_repo_for_project") as mock_get_repo:
                    mock_get_repo.return_value = "owner/repo"

                    with patch("app.api.github.github_service") as mock_github:
                        mock_github.list_pulls.return_value = [sample_pull_request, sample_pull_request_2]

                        result = await list_pull_requests(
                            request=mock_request,
                            project_id="test-project-id",
                            state="open",
                            limit=30,
                            token="test-token"
                        )

                        assert len(result) == 2
                        assert result[0].number == 42
                        assert result[1].number == 43
                        mock_github.list_pulls.assert_called_once_with("owner/repo", state="open", limit=30)


class TestGetPullRequestEndpoint:
    """Test get_pull_request endpoint function directly."""

    @pytest.mark.asyncio
    async def test_returns_pr_when_found(self, sample_pull_request):
        """Test get PR returns the pull request when found."""
        from app.api.github import get_pull_request

        mock_request = MagicMock(spec=Request)

        with patch("app.api.github.check_project_access"):
            with patch("app.api.github.check_github_auth"):
                with patch("app.api.github.get_repo_for_project") as mock_get_repo:
                    mock_get_repo.return_value = "owner/repo"

                    with patch("app.api.github.github_service") as mock_github:
                        mock_github.get_pull.return_value = sample_pull_request

                        result = await get_pull_request(
                            request=mock_request,
                            project_id="test-project-id",
                            number=42,
                            token="test-token"
                        )

                        assert result.number == 42
                        assert result.title == "Add new feature"
                        mock_github.get_pull.assert_called_once_with("owner/repo", 42)

    @pytest.mark.asyncio
    async def test_raises_404_when_not_found(self):
        """Test get PR raises 404 when not found."""
        from app.api.github import get_pull_request

        mock_request = MagicMock(spec=Request)

        with patch("app.api.github.check_project_access"):
            with patch("app.api.github.check_github_auth"):
                with patch("app.api.github.get_repo_for_project") as mock_get_repo:
                    mock_get_repo.return_value = "owner/repo"

                    with patch("app.api.github.github_service") as mock_github:
                        mock_github.get_pull.return_value = None

                        with pytest.raises(HTTPException) as exc_info:
                            await get_pull_request(
                                request=mock_request,
                                project_id="test-project-id",
                                number=999,
                                token="test-token"
                            )

                        assert exc_info.value.status_code == 404
                        assert "#999" in exc_info.value.detail


class TestCreatePullRequestEndpoint:
    """Test create_pull_request endpoint function directly."""

    @pytest.mark.asyncio
    async def test_creates_pr_successfully(self, sample_pull_request):
        """Test create PR creates and returns a pull request."""
        from app.api.github import create_pull_request, CreatePullRequest

        mock_request = MagicMock(spec=Request)
        body = CreatePullRequest(
            title="New Feature",
            body="Description",
            head="feature-branch",
            base="main"
        )

        with patch("app.api.github.check_project_access"):
            with patch("app.api.github.check_github_auth"):
                with patch("app.api.github.get_repo_for_project") as mock_get_repo:
                    mock_get_repo.return_value = "owner/repo"

                    with patch("app.api.github.github_service") as mock_github:
                        mock_github.create_pull.return_value = (sample_pull_request, None)

                        result = await create_pull_request(
                            request=mock_request,
                            project_id="test-project-id",
                            body=body,
                            token="test-token"
                        )

                        assert result.number == 42
                        mock_github.create_pull.assert_called_once_with(
                            repo="owner/repo",
                            title="New Feature",
                            body="Description",
                            head="feature-branch",
                            base="main",
                            draft=False
                        )

    @pytest.mark.asyncio
    async def test_create_broadcasts_pr_changed(self, sample_pull_request):
        """A successful PR create broadcasts branch_changed so other
        tabs/devices re-query pr-state (cross-device freshness)."""
        from unittest.mock import AsyncMock
        from app.api.github import create_pull_request, CreatePullRequest

        mock_request = MagicMock(spec=Request)
        body = CreatePullRequest(title="T", body="B", head="feature-branch", base="main")

        with patch("app.api.github.check_project_access"):
            with patch("app.api.github.check_github_auth"):
                with patch("app.api.github.get_repo_for_project", return_value="owner/repo"):
                    with patch("app.api.github.github_service") as mock_github:
                        mock_github.create_pull.return_value = (sample_pull_request, None)
                        with patch(
                            "app.api.github._broadcast_pr_changed", new_callable=AsyncMock
                        ) as mock_bc:
                            await create_pull_request(
                                request=mock_request,
                                project_id="test-project-id",
                                body=body,
                                token="test-token"
                            )
        mock_bc.assert_awaited_once_with(mock_request, "test-project-id", "feature-branch")

    @pytest.mark.asyncio
    async def test_raises_400_when_creation_fails(self):
        """Test create PR raises 400 when creation fails."""
        from app.api.github import create_pull_request, CreatePullRequest

        mock_request = MagicMock(spec=Request)
        body = CreatePullRequest(
            title="New Feature",
            body="Description",
            head="feature-branch",
            base="main"
        )

        with patch("app.api.github.check_project_access"):
            with patch("app.api.github.check_github_auth"):
                with patch("app.api.github.get_repo_for_project") as mock_get_repo:
                    mock_get_repo.return_value = "owner/repo"

                    with patch("app.api.github.github_service") as mock_github:
                        mock_github.create_pull.return_value = (None, "gh pr create failed")

                        with pytest.raises(HTTPException) as exc_info:
                            await create_pull_request(
                                request=mock_request,
                                project_id="test-project-id",
                                body=body,
                                token="test-token"
                            )

                        assert exc_info.value.status_code == 400
                        assert "Failed to create" in exc_info.value.detail


class TestMergePullRequestEndpoint:
    """Test merge_pull_request endpoint function directly."""

    @pytest.mark.asyncio
    async def test_merges_pr_successfully(self):
        """Test merge PR merges successfully."""
        from app.api.github import merge_pull_request

        mock_request = MagicMock(spec=Request)

        with patch("app.api.github.check_project_access"):
            with patch("app.api.github.check_github_auth"):
                with patch("app.api.github.get_repo_for_project") as mock_get_repo:
                    mock_get_repo.return_value = "owner/repo"

                    with patch("app.api.github.github_service") as mock_github:
                        mock_github.merge_pull.return_value = (True, None)

                        result = await merge_pull_request(
                            request=mock_request,
                            project_id="test-project-id",
                            number=42,
                            body=None,
                            token="test-token"
                        )

                        assert result["status"] == "ok"
                        assert "merged successfully" in result["message"]
                        mock_github.merge_pull.assert_called_once_with("owner/repo", 42, method="merge")

    @pytest.mark.asyncio
    async def test_merges_with_squash_method(self):
        """Test merge PR with squash method."""
        from app.api.github import merge_pull_request, MergePullRequest

        mock_request = MagicMock(spec=Request)
        body = MergePullRequest(method="squash")

        with patch("app.api.github.check_project_access"):
            with patch("app.api.github.check_github_auth"):
                with patch("app.api.github.get_repo_for_project") as mock_get_repo:
                    mock_get_repo.return_value = "owner/repo"

                    with patch("app.api.github.github_service") as mock_github:
                        mock_github.merge_pull.return_value = (True, None)

                        await merge_pull_request(
                            request=mock_request,
                            project_id="test-project-id",
                            number=42,
                            body=body,
                            token="test-token"
                        )

                        mock_github.merge_pull.assert_called_once_with("owner/repo", 42, method="squash")

    @pytest.mark.asyncio
    async def test_raises_400_when_merge_fails(self):
        """Test merge PR raises 400 when merge fails."""
        from app.api.github import merge_pull_request

        mock_request = MagicMock(spec=Request)

        with patch("app.api.github.check_project_access"):
            with patch("app.api.github.check_github_auth"):
                with patch("app.api.github.get_repo_for_project") as mock_get_repo:
                    mock_get_repo.return_value = "owner/repo"

                    with patch("app.api.github.github_service") as mock_github:
                        mock_github.merge_pull.return_value = (False, "Merge conflict")

                        with pytest.raises(HTTPException) as exc_info:
                            await merge_pull_request(
                                request=mock_request,
                                project_id="test-project-id",
                                number=42,
                                body=None,
                                token="test-token"
                            )

                        assert exc_info.value.status_code == 400
                        assert "Failed to merge" in exc_info.value.detail


class TestClosePullRequestEndpoint:
    """Test close_pull_request endpoint function directly."""

    @pytest.mark.asyncio
    async def test_closes_pr_successfully(self):
        """Test close PR closes successfully."""
        from app.api.github import close_pull_request

        mock_request = MagicMock(spec=Request)

        with patch("app.api.github.check_project_access"):
            with patch("app.api.github.check_github_auth"):
                with patch("app.api.github.get_repo_for_project") as mock_get_repo:
                    mock_get_repo.return_value = "owner/repo"

                    with patch("app.api.github.github_service") as mock_github:
                        mock_github.close_pull.return_value = (True, None)

                        result = await close_pull_request(
                            request=mock_request,
                            project_id="test-project-id",
                            number=42,
                            token="test-token"
                        )

                        assert result["status"] == "ok"
                        assert "closed" in result["message"]
                        mock_github.close_pull.assert_called_once_with("owner/repo", 42)

    @pytest.mark.asyncio
    async def test_raises_400_when_close_fails(self):
        """Test close PR raises 400 when close fails."""
        from app.api.github import close_pull_request

        mock_request = MagicMock(spec=Request)

        with patch("app.api.github.check_project_access"):
            with patch("app.api.github.check_github_auth"):
                with patch("app.api.github.get_repo_for_project") as mock_get_repo:
                    mock_get_repo.return_value = "owner/repo"

                    with patch("app.api.github.github_service") as mock_github:
                        mock_github.close_pull.return_value = (False, "PR already closed")

                        with pytest.raises(HTTPException) as exc_info:
                            await close_pull_request(
                                request=mock_request,
                                project_id="test-project-id",
                                number=42,
                                token="test-token"
                            )

                        assert exc_info.value.status_code == 400
                        assert "Failed to close" in exc_info.value.detail


class TestListWorkflowRunsEndpoint:
    """Test list_workflow_runs endpoint function directly."""

    @pytest.mark.asyncio
    async def test_returns_list_of_runs(self, sample_workflow_run, sample_workflow_run_2):
        """Test list runs returns a list of workflow runs."""
        from app.api.github import list_workflow_runs

        mock_request = MagicMock(spec=Request)

        with patch("app.api.github.check_project_access"):
            with patch("app.api.github.check_github_auth"):
                with patch("app.api.github.get_repo_for_project") as mock_get_repo:
                    mock_get_repo.return_value = "owner/repo"

                    with patch("app.api.github.github_service") as mock_github:
                        mock_github.list_runs.return_value = [sample_workflow_run, sample_workflow_run_2]

                        result = await list_workflow_runs(
                            request=mock_request,
                            project_id="test-project-id",
                            limit=10,
                            token="test-token"
                        )

                        assert len(result) == 2
                        assert result[0].id == 12345
                        assert result[1].id == 12346
                        mock_github.list_runs.assert_called_once_with("owner/repo", limit=10)


class TestGetWorkflowRunEndpoint:
    """Test get_workflow_run endpoint function directly."""

    @pytest.mark.asyncio
    async def test_returns_run_when_found(self, sample_workflow_run):
        """Test get run returns the workflow run when found."""
        from app.api.github import get_workflow_run

        mock_request = MagicMock(spec=Request)

        with patch("app.api.github.check_project_access"):
            with patch("app.api.github.check_github_auth"):
                with patch("app.api.github.get_repo_for_project") as mock_get_repo:
                    mock_get_repo.return_value = "owner/repo"

                    with patch("app.api.github.github_service") as mock_github:
                        mock_github.get_run.return_value = sample_workflow_run

                        result = await get_workflow_run(
                            request=mock_request,
                            project_id="test-project-id",
                            run_id=12345,
                            token="test-token"
                        )

                        assert result.id == 12345
                        assert result.name == "CI"
                        mock_github.get_run.assert_called_once_with("owner/repo", 12345)


class TestRerunWorkflowEndpoint:
    """Test rerun_workflow endpoint function directly."""

    @pytest.mark.asyncio
    async def test_reruns_workflow_successfully(self):
        """Test rerun workflow reruns successfully."""
        from app.api.github import rerun_workflow

        mock_request = MagicMock(spec=Request)

        with patch("app.api.github.check_project_access"):
            with patch("app.api.github.check_github_auth"):
                with patch("app.api.github.get_repo_for_project") as mock_get_repo:
                    mock_get_repo.return_value = "owner/repo"

                    with patch("app.api.github.github_service") as mock_github:
                        mock_github.rerun_workflow.return_value = True

                        result = await rerun_workflow(
                            request=mock_request,
                            project_id="test-project-id",
                            run_id=12345,
                            token="test-token"
                        )

                        assert result["status"] == "ok"
                        assert "re-run triggered" in result["message"]
                        mock_github.rerun_workflow.assert_called_once_with("owner/repo", 12345)


# =============================================================================
# Edge Cases and Error Handling Tests
# =============================================================================


# =============================================================================
# github_service.create_pull draft pass-through
# =============================================================================

class TestCreatePullDraftPassThrough:
    """The service must forward --draft to gh only when draft=True."""

    def _completed(self, returncode=1, stdout="", stderr="boom"):
        from subprocess import CompletedProcess
        return CompletedProcess(args=["gh"], returncode=returncode, stdout=stdout, stderr=stderr)

    def test_draft_true_adds_flag(self):
        from app.core.github_service import github_service

        with patch.object(github_service, "_run_gh", return_value=self._completed()) as mock_run:
            github_service.create_pull("o/r", "t", "b", "head", "main", draft=True)

        args = mock_run.call_args.args[0]
        assert "--draft" in args

    def test_draft_false_omits_flag(self):
        from app.core.github_service import github_service

        with patch.object(github_service, "_run_gh", return_value=self._completed()) as mock_run:
            github_service.create_pull("o/r", "t", "b", "head", "main", draft=False)

        args = mock_run.call_args.args[0]
        assert "--draft" not in args


# =============================================================================
# gh unavailable ≠ "no data" (finding G2)
# =============================================================================

class TestGitHubUnavailableIsNotEmpty:
    """A gh transport failure surfaces as 502. It must never be reported as an
    empty list or a 404, because the caller (and its cache) would then record
    "there is nothing here" for something it simply could not read."""

    @pytest.mark.asyncio
    async def test_list_pulls_failure_is_502_not_empty(self):
        from app.api.github import list_pull_requests

        with patch("app.api.github.check_project_access"), \
             patch("app.api.github.check_github_auth", new=AsyncMock()), \
             patch("app.api.github.get_repo_for_project", new=AsyncMock(return_value="owner/repo")), \
             patch("app.api.github.github_service") as mock_github:
            mock_github.list_pulls.side_effect = GitHubCliError(
                "gh pr list failed", stderr="API rate limit exceeded"
            )

            with pytest.raises(HTTPException) as exc_info:
                await list_pull_requests(
                    request=MagicMock(spec=Request),
                    project_id="p1",
                    state="open",
                    limit=30,
                    token="t",
                )

        assert exc_info.value.status_code == 502
        assert "rate limit" in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_get_pull_failure_is_502_while_missing_is_404(self):
        from app.api.github import get_pull_request

        async def _call():
            return await get_pull_request(
                request=MagicMock(spec=Request), project_id="p1", number=42, token="t"
            )

        with patch("app.api.github.check_project_access"), \
             patch("app.api.github.check_github_auth", new=AsyncMock()), \
             patch("app.api.github.get_repo_for_project", new=AsyncMock(return_value="owner/repo")), \
             patch("app.api.github.github_service") as mock_github:
            mock_github.get_pull.side_effect = GitHubCliError("gh pr view failed")
            with pytest.raises(HTTPException) as unavailable:
                await _call()

            mock_github.get_pull.side_effect = None
            mock_github.get_pull.return_value = None
            with pytest.raises(HTTPException) as missing:
                await _call()

        assert unavailable.value.status_code == 502
        assert missing.value.status_code == 404


    @pytest.mark.asyncio
    async def test_status_reports_gh_unavailability_without_denying_the_repo(self):
        from app.api.github import get_github_status

        with patch("app.api.github.check_project_access"), \
             patch("app.api.github.get_project_path_async", new=AsyncMock(return_value="/p")), \
             patch("app.api.github.github_service") as mock_github:
            mock_github.is_authenticated.return_value = True
            mock_github.get_repo_from_remote.return_value = "owner/repo"
            mock_github.get_repo_info.side_effect = GitHubCliError(
                "gh repo view failed", stderr="HTTP 503"
            )

            result = await get_github_status(
                request=MagicMock(spec=Request), project_id="p1", token="t"
            )

        assert result.authenticated is True
        assert result.repo == "owner/repo"
        assert "unavailable" in result.error


class TestEndpointsStayOffTheEventLoop:
    """G1: no gh subprocess may run on the loop thread."""

    @pytest.mark.asyncio
    async def test_list_pulls_runs_gh_in_a_worker_thread(self, sample_pull_request):
        import threading

        from app.api.github import list_pull_requests

        loop_thread = threading.current_thread().ident
        seen = {}

        def _list_pulls(*args, **kwargs):
            seen["thread"] = threading.current_thread().ident
            return [sample_pull_request]

        with patch("app.api.github.check_project_access"), \
             patch("app.api.github.check_github_auth", new=AsyncMock()), \
             patch("app.api.github.get_repo_for_project", new=AsyncMock(return_value="owner/repo")), \
             patch("app.api.github.github_service") as mock_github:
            mock_github.list_pulls.side_effect = _list_pulls

            result = await list_pull_requests(
                request=MagicMock(spec=Request),
                project_id="p1",
                state="open",
                limit=30,
                token="t",
            )

        assert len(result) == 1
        assert seen["thread"] != loop_thread

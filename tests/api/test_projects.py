"""
Unit tests for projects API endpoints.

Tests cover:
- Project CRUD operations (create, read, update, delete)
- File operations (list, upload, download, rename, delete)
- Folder operations (create, list)
- Worktree sync endpoint
- Authentication and authorization
- Access control for API users
- Path validation and security
- Error handling and edge cases
"""

import os
import subprocess

import pytest
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, patch, MagicMock

from fastapi import FastAPI

from app.api.projects import router, validate_project_path, normalize_docker_path, check_project_access
from app.api.auth import require_auth, require_admin
from tests.api.helpers import client as client, sample_project as sample_project  # noqa: F401  (fixtures)


# =============================================================================
# Fixtures
# =============================================================================

@pytest.fixture
def mock_settings(temp_dir):
    """Mock settings with temporary workspace directory."""
    mock_settings_obj = MagicMock()
    mock_settings_obj.workspace_dir = temp_dir
    mock_settings_obj.effective_workspace_dir = temp_dir
    return mock_settings_obj


@pytest.fixture
def project_dir(mock_database, sample_project, temp_dir):
    """The sample project, served by the mock database, with its folder created."""
    mock_database.get_project.return_value = sample_project
    project_dir = temp_dir / "test-project"
    project_dir.mkdir()
    return project_dir


@pytest.fixture
def mock_database():
    """Mock database module."""
    with patch("app.api.projects.database") as mock_db:
        yield mock_db


@pytest.fixture
def mock_api_user():
    """Mock for get_api_user_from_request.

    check_project_access lives in app.api.common and reads the name from that
    module's namespace, while list_projects calls the copy imported into
    app.api.projects — patch both so a single fixture governs access checks.
    """
    with patch("app.api.projects.get_api_user_from_request") as mock, \
         patch("app.api.common.get_api_user_from_request", new=mock):
        mock.return_value = None  # Default to admin (no api user)
        yield mock


@pytest.fixture
def app(mock_database, mock_settings, mock_api_user):
    """Create a FastAPI app with the projects router and mocked dependencies."""
    # Path composition happens in app.core.project_utils (get_project_working_dir*),
    # which reads project_utils.settings.effective_workspace_dir; projects.py also
    # references settings.effective_workspace_dir directly. Patch both so the temp
    # workspace applies.
    with patch("app.api.projects.settings", mock_settings), \
         patch("app.core.project_utils.settings", mock_settings):
        app = FastAPI()
        app.include_router(router)

        # Override auth dependencies
        app.dependency_overrides[require_auth] = lambda: "test-session-token"
        app.dependency_overrides[require_admin] = lambda: "test-admin-token"

        yield app


# =============================================================================
# Test Module Imports
# =============================================================================


# =============================================================================
# Test Utility Functions
# =============================================================================

class TestValidateProjectPath:
    """Test path validation utility."""

    def test_valid_path_within_workspace(self, temp_dir):
        """Valid path within workspace should be accepted."""
        mock_settings = MagicMock()
        mock_settings.effective_workspace_dir = temp_dir

        with patch("app.api.projects.settings", mock_settings):
            # Create the path first
            test_path = temp_dir / "valid-project"
            test_path.mkdir()
            result = validate_project_path("valid-project")
            assert result == test_path

    def test_path_escape_attempt_rejected(self, temp_dir):
        """Path traversal attempts should be rejected."""
        from fastapi import HTTPException
        mock_settings = MagicMock()
        mock_settings.effective_workspace_dir = temp_dir

        with patch("app.api.projects.settings", mock_settings):
            with pytest.raises(HTTPException) as exc_info:
                validate_project_path("../../../etc/passwd")
            assert exc_info.value.status_code == 400
            assert "Path escapes workspace boundary" in exc_info.value.detail


class TestNormalizeDockerPath:
    """Test Docker mode path normalization."""

    def test_absolute_workspace_path_normalized_in_docker_mode(self, temp_dir):
        """Absolute workspace path should be converted to relative in Docker mode."""
        mock_settings_obj = MagicMock()
        mock_settings_obj.effective_workspace_dir = temp_dir

        with patch("app.api.projects.settings", mock_settings_obj), \
             patch("app.api.projects.is_local_mode", return_value=False):
            result = normalize_docker_path(str(temp_dir / "my-project"))
            assert result == "my-project"


    def test_absolute_path_outside_workspace_unchanged_in_docker_mode(self, temp_dir):
        """Absolute path outside workspace should remain unchanged in Docker mode."""
        mock_settings_obj = MagicMock()
        mock_settings_obj.effective_workspace_dir = temp_dir

        with patch("app.api.projects.settings", mock_settings_obj), \
             patch("app.api.projects.is_local_mode", return_value=False):
            result = normalize_docker_path("/etc/something")
            assert result == "/etc/something"


    def test_validate_rejects_outside_workspace_in_docker_mode(self, temp_dir):
        """validate_project_path should reject absolute paths outside workspace in Docker mode."""
        from fastapi import HTTPException
        mock_settings_obj = MagicMock()
        mock_settings_obj.effective_workspace_dir = temp_dir

        with patch("app.api.projects.settings", mock_settings_obj), \
             patch("app.api.projects.is_local_mode", return_value=False):
            with pytest.raises(HTTPException) as exc_info:
                validate_project_path("/etc/passwd")
            assert exc_info.value.status_code == 400

    def test_create_project_with_absolute_workspace_path_in_docker_mode(
        self, client, mock_database, temp_dir, mock_settings
    ):
        """Creating a project with absolute workspace path should work in Docker mode."""
        mock_database.get_project.return_value = None
        mock_database.create_project.return_value = {
            "id": "ai-dungeon",
            "name": "AI Dungeon",
            "description": None,
            "path": "ai-dungeon",
            "settings": {},
            "created_at": "2024-01-15T10:30:00",
            "updated_at": "2024-01-15T10:30:00"
        }

        with patch("app.api.projects.is_local_mode", return_value=False):
            response = client.post(
                "/api/v1/projects",
                json={
                    "id": "ai-dungeon",
                    "name": "AI Dungeon",
                    "path": str(temp_dir / "ai-dungeon")
                }
            )

        assert response.status_code == 201
        data = response.json()
        assert data["id"] == "ai-dungeon"
        # Verify the directory was created
        assert (temp_dir / "ai-dungeon").exists()
        # Verify the db_path is stored as relative, not absolute
        call_kwargs = mock_database.create_project.call_args
        assert call_kwargs.kwargs.get("path") == "ai-dungeon" or call_kwargs[1].get("path") == "ai-dungeon"


class TestCheckProjectAccess:
    """Test project access control."""

    def test_admin_has_full_access(self):
        """Admin user should have access to any project."""
        request = MagicMock()
        with patch("app.api.common.get_api_user_from_request") as mock_api_user:
            mock_api_user.return_value = None  # Admin has no api_user
            # Should not raise
            check_project_access(request, "any-project")

    def test_api_user_with_matching_project(self):
        """API user should access their assigned project."""
        request = MagicMock()
        with patch("app.api.common.get_api_user_from_request") as mock_api_user:
            mock_api_user.return_value = {
                "id": "user-1",
                "project_id": "test-project"
            }
            # Should not raise
            check_project_access(request, "test-project")

    def test_api_user_denied_other_project(self):
        """API user should be denied access to other projects."""
        from fastapi import HTTPException
        request = MagicMock()
        with patch("app.api.common.get_api_user_from_request") as mock_api_user:
            mock_api_user.return_value = {
                "id": "user-1",
                "project_id": "project-a"
            }
            with pytest.raises(HTTPException) as exc_info:
                check_project_access(request, "project-b")
            assert exc_info.value.status_code == 403
            assert "Access denied" in exc_info.value.detail

    def test_api_user_without_project_restriction(self):
        """API user without project_id should have full access."""
        request = MagicMock()
        with patch("app.api.common.get_api_user_from_request") as mock_api_user:
            mock_api_user.return_value = {
                "id": "user-1",
                "project_id": None
            }
            # Should not raise
            check_project_access(request, "any-project")


# =============================================================================
# Test List Projects Endpoint
# =============================================================================

class TestListProjects:
    """Test GET /api/v1/projects endpoint."""

    def test_list_projects_success(self, client, mock_database, sample_project):
        """Should return list of all projects for admin."""
        mock_database.get_all_projects.return_value = [sample_project]

        response = client.get("/api/v1/projects")

        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        assert data[0]["id"] == "test-project"
        assert data[0]["name"] == "Test Project"


    def test_list_projects_api_user_sees_only_assigned(self, client, mock_database, mock_api_user, sample_project):
        """API user with project should only see their project."""
        mock_api_user.return_value = {
            "id": "user-1",
            "project_id": "test-project"
        }
        mock_database.get_project.return_value = sample_project

        response = client.get("/api/v1/projects")

        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        assert data[0]["id"] == "test-project"
        mock_database.get_project.assert_called_with("test-project")


    def test_list_projects_backfills_missing_link_group(self, client, mock_database, sample_project):
        """A project with NULL link_group_id gets one derived from its git remote."""
        mock_database.get_all_projects.return_value = [dict(sample_project, link_group_id=None)]
        mock_database.get_remote_urls_for_projects.return_value = {
            "test-project": "https://github.com/Owner/Repo.git"
        }
        expected = "git:" + __import__("hashlib").sha256(
            b"https://github.com/owner/repo"
        ).hexdigest()[:16]

        response = client.get("/api/v1/projects")

        assert response.status_code == 200
        mock_database.set_project_link_group.assert_called_once_with("test-project", expected)
        assert response.json()[0]["link_group_id"] == expected

    def test_list_projects_keeps_locked_link_group(self, client, mock_database, sample_project):
        """A manually linked (locked) row keeps its manual group."""
        locked = dict(
            sample_project,
            link_group_id="manual:abc",
            settings={"link_group_locked": True},
        )
        mock_database.get_all_projects.return_value = [locked]

        response = client.get("/api/v1/projects")

        assert response.status_code == 200
        mock_database.get_remote_urls_for_projects.assert_not_called()
        mock_database.set_project_link_group.assert_not_called()
        assert response.json()[0]["link_group_id"] == "manual:abc"


    def test_link_group_write_happens_once_then_never_again(
        self, client, mock_database, sample_project
    ):
        """The derivation persists, so the next listing has nothing to do."""
        mock_database.get_all_projects.return_value = [
            dict(sample_project, link_group_id=None)
        ]
        mock_database.get_remote_urls_for_projects.return_value = {
            "test-project": "https://github.com/Owner/Repo.git"
        }

        assert client.get("/api/v1/projects").status_code == 200
        assert mock_database.set_project_link_group.call_count == 1

        # The row now carries the derived group (as the DB row would).
        mock_database.get_all_projects.return_value = [
            dict(sample_project, link_group_id="git:whatever")
        ]
        mock_database.set_project_link_group.reset_mock()
        mock_database.get_remote_urls_for_projects.reset_mock()

        assert client.get("/api/v1/projects").status_code == 200
        mock_database.set_project_link_group.assert_not_called()
        mock_database.get_remote_urls_for_projects.assert_not_called()


    def test_list_projects_backfill_failure_does_not_break_listing(self, client, mock_database, sample_project):
        """A backfill error degrades to the plain project list."""
        mock_database.get_all_projects.return_value = [dict(sample_project, link_group_id=None)]
        mock_database.get_remote_urls_for_projects.side_effect = RuntimeError("db down")

        response = client.get("/api/v1/projects")

        assert response.status_code == 200
        assert len(response.json()) == 1


# =============================================================================
# Test Get Project Endpoint
# =============================================================================

class TestGetProject:
    """Test GET /api/v1/projects/{project_id} endpoint."""

    def test_get_project_success(self, client, mock_database, sample_project):
        """Should return project details."""
        mock_database.get_project.return_value = sample_project

        response = client.get("/api/v1/projects/test-project")

        assert response.status_code == 200
        data = response.json()
        assert data["id"] == "test-project"
        assert data["name"] == "Test Project"
        assert data["description"] == "A test project"

    def test_get_project_not_found(self, client, mock_database):
        """Should return 404 for non-existent project."""
        mock_database.get_project.return_value = None

        response = client.get("/api/v1/projects/nonexistent")

        assert response.status_code == 404
        assert "not found" in response.json()["detail"].lower()

    def test_get_project_access_denied(self, client, mock_database, mock_api_user, sample_project):
        """API user should be denied access to other projects."""
        mock_api_user.return_value = {
            "id": "user-1",
            "project_id": "other-project"
        }
        mock_database.get_project.return_value = sample_project

        response = client.get("/api/v1/projects/test-project")

        assert response.status_code == 403
        assert "Access denied" in response.json()["detail"]


# =============================================================================
# Test Create Project Endpoint
# =============================================================================

class TestCreateProject:
    """Test POST /api/v1/projects endpoint."""

    def test_create_project_success(self, client, mock_database, temp_dir, mock_settings):
        """Should create a new project."""
        mock_database.get_project.return_value = None  # No existing project
        mock_database.create_project.return_value = {
            "id": "new-project",
            "name": "New Project",
            "description": "Description",
            "path": "new-project",
            "settings": {},
            "created_at": "2024-01-15T10:30:00",
            "updated_at": "2024-01-15T10:30:00"
        }

        response = client.post(
            "/api/v1/projects",
            json={
                "id": "new-project",
                "name": "New Project",
                "description": "Description"
            }
        )

        assert response.status_code == 201
        data = response.json()
        assert data["id"] == "new-project"
        assert data["name"] == "New Project"
        mock_database.create_project.assert_called_once()


    def test_create_project_conflict(self, client, mock_database, sample_project):
        """Should return 409 if project already exists."""
        mock_database.get_project.return_value = sample_project

        response = client.post(
            "/api/v1/projects",
            json={
                "id": "test-project",
                "name": "Duplicate Project"
            }
        )

        assert response.status_code == 409
        assert "already exists" in response.json()["detail"].lower()


# =============================================================================
# Test Update Project Endpoint
# =============================================================================


# =============================================================================
# Test Delete Project Endpoint
# =============================================================================

class TestDeleteProject:
    """Test DELETE /api/v1/projects/{project_id} endpoint."""

    def test_delete_project_success(self, client, mock_database, sample_project):
        """Should remove the project and its chats on this worker."""
        mock_database.get_project.return_value = sample_project

        with patch("app.api.projects.project_removal.remove_projects", new_callable=AsyncMock) as remove:
            remove.return_value = {"removed": ["test-project"], "kept": [], "chats_removed": 0}
            response = client.delete("/api/v1/projects/test-project")

        assert response.status_code == 204
        assert remove.await_args.args[0] == ["test-project"]


    def test_delete_refuses_another_workers_project(self, client, mock_database, sample_project):
        """A row another instance owns on a shared database is not this worker's to delete."""
        mock_database.get_project.return_value = {**sample_project, "instance_id": "another-instance"}

        with patch("app.api.projects.project_removal.remove_projects", new_callable=AsyncMock) as remove, \
             patch("app.api.projects.project_removal.preview") as count:
            response = client.delete("/api/v1/projects/test-project")
            preview = client.get("/api/v1/projects/test-project/removal")

        assert response.status_code == 404
        assert preview.status_code == 404
        remove.assert_not_awaited()
        count.assert_not_called()
        mock_database.delete_project.assert_not_called()


# =============================================================================
# Test List Files Endpoint
# =============================================================================

class TestListProjectFiles:
    """Test GET /api/v1/projects/{project_id}/files endpoint."""

    def test_list_files_success(self, client, project_dir):
        """Should list files in project directory."""
        # Create test files
        (project_dir / "file1.txt").write_text("content1")
        (project_dir / "file2.py").write_text("content2")
        (project_dir / "subdir").mkdir()

        response = client.get("/api/v1/projects/test-project/files")

        assert response.status_code == 200
        data = response.json()
        assert "files" in data
        assert data["projectId"] == "test-project"

        # Check files are returned
        file_names = [f["name"] for f in data["files"]]
        assert "file1.txt" in file_names
        assert "file2.py" in file_names
        assert "subdir" in file_names


    def test_list_files_hide_hidden_by_default(self, client, project_dir):
        """Should hide hidden files by default."""
        (project_dir / ".hidden").write_text("hidden")
        (project_dir / "visible.txt").write_text("visible")

        response = client.get("/api/v1/projects/test-project/files")

        assert response.status_code == 200
        data = response.json()
        file_names = [f["name"] for f in data["files"]]
        assert ".hidden" not in file_names
        assert "visible.txt" in file_names


    def test_list_files_rejects_traversal_outside_project(self, client, mock_database, sample_project, temp_dir, mock_settings):
        """A ``../`` path must not list a sibling directory of the project."""
        mock_database.get_project.return_value = sample_project
        (temp_dir / "test-project").mkdir()
        (temp_dir / "other-project").mkdir()

        response = client.get("/api/v1/projects/test-project/files?path=../other-project")

        assert response.status_code == 400


class TestListProjectFilesSessionCheckout:
    """GET /projects/{id}/files?session_id= lists a session's checkout, confined to it."""

    @pytest.fixture
    def checkout(self, temp_dir):
        checkout = temp_dir / "checkout"
        (checkout / "src").mkdir(parents=True)
        (checkout / "src" / "main.py").write_text("x")
        (temp_dir / "outside").mkdir()
        (temp_dir / "outside" / "secret.txt").write_text("s")
        with patch("app.core.project_resolver.resolve_existing_cwd", return_value=str(checkout)):
            yield checkout

    def _session(self, project_id="test-project", **extra):
        return {"id": "s1", "project_id": project_id, **extra}

    def test_lists_session_checkout(self, client, mock_database, checkout):
        mock_database.get_session.return_value = self._session()

        response = client.get("/api/v1/projects/test-project/files?session_id=s1&path=src")

        assert response.status_code == 200
        assert [f["name"] for f in response.json()["files"]] == ["main.py"]

    @pytest.mark.parametrize("path", ["..", "../outside", "src/../../outside"])
    def test_rejects_relative_traversal(self, client, mock_database, checkout, path):
        mock_database.get_session.return_value = self._session()

        response = client.get("/api/v1/projects/test-project/files", params={"session_id": "s1", "path": path})

        assert response.status_code == 400
        assert "secret.txt" not in response.text

    def test_rejects_absolute_path(self, client, mock_database, checkout, temp_dir):
        mock_database.get_session.return_value = self._session()

        response = client.get(
            "/api/v1/projects/test-project/files",
            params={"session_id": "s1", "path": str(temp_dir / "outside")},
        )

        assert response.status_code == 400

    def test_session_from_another_project_is_not_found(self, client, mock_database, checkout):
        mock_database.get_session.return_value = self._session(project_id="other-project")

        response = client.get("/api/v1/projects/test-project/files?session_id=s1")

        assert response.status_code == 404
        mock_database.get_project.assert_not_called()

    def test_restricted_api_user_denied_foreign_profile_session(self, client, mock_database, mock_api_user, checkout):
        mock_api_user.return_value = {"id": "u1", "project_id": "test-project", "profile_ids": ["mine"]}
        mock_database.get_session.return_value = self._session(profile_id="theirs")

        response = client.get("/api/v1/projects/test-project/files?session_id=s1")

        assert response.status_code == 403


    def test_chat_history_rejects_worktree_from_another_project(self, client, mock_database):
        mock_database.get_worktree.return_value = {"id": "wt1", "repository_id": "repo-other", "worktree_path": "/elsewhere"}
        mock_database.get_git_repository_by_project.return_value = {"id": "repo-mine"}

        with patch("app.core.jsonl_parser.list_chat_history_sessions", return_value=[]) as listing:
            response = client.get("/api/v1/projects/test-project/chat-history?worktree_id=wt1")

        assert response.status_code == 404
        mock_database.get_git_repository_by_project.assert_called_once_with("test-project")
        listing.assert_not_called()

    def test_chat_history_lists_worktree_of_this_project(self, client, mock_database):
        mock_database.get_worktree.return_value = {"id": "wt1", "repository_id": "repo-mine", "worktree_path": "/wt"}
        mock_database.get_git_repository_by_project.return_value = {"id": "repo-mine"}

        with patch("app.api.projects.get_worktree_working_dir", return_value="/wt"), \
             patch("app.core.jsonl_parser.list_chat_history_sessions", return_value=[]) as listing:
            response = client.get("/api/v1/projects/test-project/chat-history?worktree_id=wt1")

        assert response.status_code == 200
        assert listing.call_args.kwargs["working_dir"] == "/wt"


# =============================================================================
# Test Upload File Endpoint
# =============================================================================

class TestUploadFile:
    """Test POST /api/v1/projects/{project_id}/upload endpoint."""

    def test_upload_file_success(self, client, project_dir):
        """Should upload file successfully."""
        files = {"file": ("test.txt", BytesIO(b"file content"), "text/plain")}
        response = client.post(
            "/api/v1/projects/test-project/upload",
            files=files,
            data={"path": ""}
        )

        assert response.status_code == 200
        data = response.json()
        assert data["filename"] == "test.txt"
        assert data["size"] == 12  # len("file content")


    def test_upload_file_duplicate_renames(self, client, project_dir):
        """Should rename duplicate files with counter."""
        uploads_dir = project_dir / "uploads"
        uploads_dir.mkdir()
        (uploads_dir / "test.txt").write_text("existing")

        files = {"file": ("test.txt", BytesIO(b"new content"), "text/plain")}
        response = client.post(
            "/api/v1/projects/test-project/upload",
            files=files,
            data={"path": ""}
        )

        assert response.status_code == 200
        data = response.json()
        assert data["filename"] == "test_1.txt"

    def test_upload_file_invalid_filename(self, client, project_dir):
        """Should reject hidden/invalid filenames."""
        files = {"file": (".hidden", BytesIO(b"content"), "text/plain")}
        response = client.post(
            "/api/v1/projects/test-project/upload",
            files=files,
            data={"path": ""}
        )

        assert response.status_code == 400
        assert "Invalid filename" in response.json()["detail"]


# =============================================================================
# Test Download File Endpoint
# =============================================================================

class TestDownloadFile:
    """Test GET /api/v1/projects/{project_id}/files/download endpoint."""

    def test_download_file_success(self, client, project_dir):
        """Should download file successfully."""
        (project_dir / "download.txt").write_text("file content")

        response = client.get("/api/v1/projects/test-project/files/download?path=download.txt")

        assert response.status_code == 200
        assert response.content == b"file content"


# =============================================================================
# Test Create Folder Endpoint
# =============================================================================

class TestCreateFolder:
    """Test POST /api/v1/projects/{project_id}/files/folder endpoint."""

    def test_create_folder_success(self, client, project_dir):
        """Should create folder successfully."""
        response = client.post(
            "/api/v1/projects/test-project/files/folder",
            json={"name": "newfolder"}
        )

        assert response.status_code == 200
        data = response.json()
        assert data["name"] == "newfolder"
        assert data["type"] == "directory"
        assert (project_dir / "newfolder").exists()


    def test_create_folder_already_exists(self, client, project_dir):
        """Should return 409 if folder already exists."""
        (project_dir / "existing").mkdir()

        response = client.post(
            "/api/v1/projects/test-project/files/folder",
            json={"name": "existing"}
        )

        assert response.status_code == 409
        assert "already exists" in response.json()["detail"].lower()


# =============================================================================
# Test Rename File/Folder Endpoint
# =============================================================================

class TestRenameFileOrFolder:
    """Test PUT /api/v1/projects/{project_id}/files/rename endpoint."""

    def test_rename_file_success(self, client, project_dir):
        """Should rename file successfully."""
        (project_dir / "oldname.txt").write_text("content")

        response = client.put(
            "/api/v1/projects/test-project/files/rename?path=oldname.txt",
            json={"new_name": "newname.txt"}
        )

        assert response.status_code == 200
        data = response.json()
        assert data["name"] == "newname.txt"
        assert data["type"] == "file"
        assert not (project_dir / "oldname.txt").exists()
        assert (project_dir / "newname.txt").exists()


    def test_rename_invalid_name(self, client, project_dir):
        """Should reject names with slashes."""
        (project_dir / "file.txt").write_text("content")

        response = client.put(
            "/api/v1/projects/test-project/files/rename?path=file.txt",
            json={"new_name": "path/to/file.txt"}
        )

        assert response.status_code == 400
        assert "Invalid name" in response.json()["detail"]

    def test_rename_target_exists(self, client, project_dir):
        """Should return 409 if target already exists."""
        (project_dir / "source.txt").write_text("source")
        (project_dir / "target.txt").write_text("target")

        response = client.put(
            "/api/v1/projects/test-project/files/rename?path=source.txt",
            json={"new_name": "target.txt"}
        )

        assert response.status_code == 409
        assert "already exists" in response.json()["detail"].lower()


# =============================================================================
# Test Delete File/Folder Endpoint
# =============================================================================

class TestDeleteFileOrFolder:
    """Test DELETE /api/v1/projects/{project_id}/files endpoint."""

    def test_delete_file_success(self, client, project_dir):
        """Should delete file successfully."""
        (project_dir / "todelete.txt").write_text("content")

        response = client.delete("/api/v1/projects/test-project/files?path=todelete.txt")

        assert response.status_code == 200
        assert response.json()["deleted"] == "todelete.txt"
        assert not (project_dir / "todelete.txt").exists()

    def test_delete_folder_success(self, client, project_dir):
        """Should delete folder recursively."""
        folder = project_dir / "todelete"
        folder.mkdir()
        (folder / "nested.txt").write_text("nested")

        response = client.delete("/api/v1/projects/test-project/files?path=todelete")

        assert response.status_code == 200
        assert not folder.exists()

    def test_delete_project_root_rejected(self, client, project_dir):
        """Should reject deleting project root."""
        response = client.delete("/api/v1/projects/test-project/files?path=.")

        assert response.status_code == 400
        assert "Cannot delete project root" in response.json()["detail"]


class TestProjectFileRoutesStayInProject:
    """Download, create-folder, rename, delete and upload are confined to the project.

    The workspace boundary alone lets ``../other-project`` through, so each route
    must also reject paths that leave the project directory, and upload must reject
    a session or worktree that belongs to another project.
    """

    TRAVERSALS = ["..", "../other-project", "sub/../../other-project"]

    @pytest.fixture
    def layout(self, mock_database, sample_project, temp_dir, mock_settings):
        mock_database.get_project.return_value = sample_project
        project_dir = temp_dir / "test-project"
        (project_dir / "sub").mkdir(parents=True)
        other = temp_dir / "other-project"
        other.mkdir()
        (other / "secret.txt").write_text("secret")
        return project_dir, other

    @pytest.mark.parametrize("path", ["../other-project/secret.txt", "sub/../../other-project/secret.txt"])
    def test_download_rejects_traversal(self, client, layout, path):
        response = client.get("/api/v1/projects/test-project/files/download", params={"path": path})

        assert response.status_code == 400
        assert "secret" not in response.text


    def test_download_absolute_path_stays_in_project(self, client, layout):
        _, other = layout

        response = client.get(
            "/api/v1/projects/test-project/files/download", params={"path": str(other / "secret.txt")}
        )

        # Drive-qualified paths are refused before the POSIX leading-slash
        # compatibility path can reinterpret them beneath the project.
        assert response.status_code == (400 if other.drive else 404)
        assert "secret" not in response.text

    @pytest.mark.parametrize("path", TRAVERSALS)
    def test_create_folder_rejects_traversal(self, client, layout, temp_dir, path):
        response = client.post(
            "/api/v1/projects/test-project/files/folder", params={"path": path}, json={"name": "planted"}
        )

        assert response.status_code == 400
        assert not (temp_dir / "other-project" / "planted").exists()
        assert not (temp_dir / "planted").exists()


    @pytest.mark.parametrize("path", ["../other-project/secret.txt", "sub/../../other-project/secret.txt"])
    def test_rename_rejects_traversal(self, client, layout, path):
        _, other = layout

        response = client.put(
            "/api/v1/projects/test-project/files/rename", params={"path": path}, json={"new_name": "moved.txt"}
        )

        assert response.status_code == 400
        assert (other / "secret.txt").exists()

    @pytest.mark.parametrize("path", ["", "."])
    def test_rename_rejects_project_root(self, client, layout, temp_dir, path):
        response = client.put(
            "/api/v1/projects/test-project/files/rename", params={"path": path}, json={"new_name": "renamed"}
        )

        assert response.status_code == 400
        assert (temp_dir / "test-project").is_dir()
        assert not (temp_dir / "renamed").exists()

    @pytest.mark.parametrize("path", TRAVERSALS)
    def test_delete_rejects_traversal(self, client, layout, path):
        project_dir, other = layout

        response = client.delete("/api/v1/projects/test-project/files", params={"path": path})

        assert response.status_code == 400
        assert (other / "secret.txt").exists()
        assert project_dir.is_dir()


    def test_delete_inside_project_still_works(self, client, layout):
        project_dir, _ = layout
        (project_dir / "sub" / "gone.txt").write_text("x")

        response = client.delete("/api/v1/projects/test-project/files", params={"path": "sub/gone.txt"})

        assert response.status_code == 200
        assert not (project_dir / "sub" / "gone.txt").exists()

    @pytest.fixture
    def alias(self, layout, requires_symlinks):
        """``real/keep.txt`` plus ``alias -> real`` and ``sub/link.txt -> ../real/keep.txt``."""
        project_dir, _ = layout
        real = project_dir / "real"
        real.mkdir()
        (real / "keep.txt").write_text("keep")
        (project_dir / "alias").symlink_to(real, target_is_directory=True)
        (project_dir / "sub" / "link.txt").symlink_to(real / "keep.txt")
        return project_dir

    @pytest.mark.parametrize("path", ["alias", "/alias", "sub/link.txt"])
    def test_delete_removes_the_symlink_not_its_target(self, client, alias, path):
        response = client.delete("/api/v1/projects/test-project/files", params={"path": path})

        assert response.status_code == 200
        assert not (alias / path.lstrip("/")).is_symlink()
        assert (alias / "real" / "keep.txt").read_text() == "keep"


    @pytest.mark.parametrize("path, new_name", [("alias", "renamed"), ("sub/link.txt", "moved.txt")])
    def test_rename_renames_the_symlink_not_its_target(self, client, alias, path, new_name):
        response = client.put(
            "/api/v1/projects/test-project/files/rename", params={"path": path}, json={"new_name": new_name}
        )

        assert response.status_code == 200
        link = alias / path
        renamed = link.parent / new_name
        assert not link.is_symlink()
        assert renamed.is_symlink()
        assert response.json()["path"] == str(renamed.relative_to(alias))
        assert (alias / "real" / "keep.txt").read_text() == "keep"
        assert not (alias / "real" / new_name).exists()

    @pytest.mark.parametrize("operation", ["delete", "rename"])
    @pytest.mark.parametrize("path", ["broken/../alias", "missing/../alias"])
    def test_link_reached_past_a_missing_folder_is_not_followed(self, client, alias, path, operation):
        """The OS cannot probe such a path as written, though it resolves."""
        (alias / "broken").symlink_to(alias / "gone")
        url = "/api/v1/projects/test-project/files"

        if operation == "delete":
            response = client.delete(url, params={"path": path})
        else:
            response = client.put(f"{url}/rename", params={"path": path}, json={"new_name": "renamed"})

        assert response.status_code == 200
        assert (alias / "real" / "keep.txt").read_text() == "keep"
        assert not (alias / "alias").is_symlink()
        assert (alias / "renamed").is_symlink() == (operation == "rename")

    @pytest.mark.parametrize("operation", ["delete", "rename"])
    @pytest.mark.parametrize("path", [
        "alias/sub/..", "alias/missing/..", "alias/..", "sub/..", "..", "alias/sub/../", "alias/sub/../.",
    ])
    def test_path_ending_in_dotdot_is_refused(self, client, alias, path, operation):
        """It names whatever folder it resolves to, which can be a link's target."""
        (alias / "real" / "sub").mkdir()
        before = sorted(str(p) for p in alias.rglob("*"))
        url = "/api/v1/projects/test-project/files"

        if operation == "delete":
            response = client.delete(url, params={"path": path})
        else:
            response = client.put(f"{url}/rename", params={"path": path}, json={"new_name": "taken"})

        assert response.status_code == 400
        assert response.json()["detail"] == 'Path cannot end in ".."'
        assert sorted(str(p) for p in alias.rglob("*")) == before

    @pytest.mark.parametrize("operation", ["delete", "rename"])
    def test_link_out_of_the_project_is_refused(self, client, alias, layout, operation):
        _, other = layout
        (alias / "escape").symlink_to(other, target_is_directory=True)
        url = "/api/v1/projects/test-project/files"

        if operation == "delete":
            response = client.delete(url, params={"path": "escape"})
        else:
            response = client.put(f"{url}/rename", params={"path": "escape"}, json={"new_name": "taken"})

        assert response.status_code == 400
        assert (alias / "escape").is_symlink() and (other / "secret.txt").exists()

    @pytest.mark.skipif(os.name != "nt", reason="Win32 name aliases")
    @pytest.mark.parametrize("path", ["...", "sub.", "sub ", "sub::$INDEX_ALLOCATION"])
    def test_windows_name_aliases_are_refused(self, client, layout, path):
        """Windows strips trailing dots and spaces, so ``...`` is the project itself."""
        project_dir, _ = layout
        url = "/api/v1/projects/test-project/files"

        assert client.delete(url, params={"path": path}).status_code == 400
        assert client.put(f"{url}/rename", params={"path": path}, json={"new_name": "taken"}).status_code == 400
        assert (project_dir / "sub").is_dir()

    def test_rename_does_not_replace_a_dangling_symlink(self, client, alias):
        (alias / "real" / "taken.txt").symlink_to(alias / "gone")

        response = client.put(
            "/api/v1/projects/test-project/files/rename",
            params={"path": "real/keep.txt"}, json={"new_name": "taken.txt"},
        )

        assert response.status_code == 409
        assert (alias / "real" / "taken.txt").is_symlink()
        assert (alias / "real" / "keep.txt").read_text() == "keep"

    @pytest.mark.skipif(os.name != "nt", reason="junctions are a Windows link")
    def test_junction_is_renamed_and_deleted_as_a_link(self, client, layout):
        project_dir, _ = layout
        real = project_dir / "real"
        real.mkdir()
        (real / "keep.txt").write_text("keep")
        subprocess.run(["cmd", "/c", "mklink", "/J", str(project_dir / "alias"), str(real)],
                       check=True, capture_output=True)

        response = client.put(
            "/api/v1/projects/test-project/files/rename", params={"path": "alias"}, json={"new_name": "renamed"}
        )
        assert response.status_code == 200
        assert (real / "keep.txt").read_text() == "keep"
        response = client.delete("/api/v1/projects/test-project/files", params={"path": "renamed"})
        assert response.status_code == 200
        assert not os.path.lexists(project_dir / "renamed")
        assert (real / "keep.txt").read_text() == "keep"

    def test_delete_through_a_symlinked_directory_stays_confined(self, client, layout, temp_dir, requires_symlinks):
        project_dir, other = layout
        (project_dir / "out").symlink_to(other, target_is_directory=True)

        response = client.delete("/api/v1/projects/test-project/files", params={"path": "out/secret.txt"})

        assert response.status_code == 400
        assert (other / "secret.txt").exists()

    def test_upload_rejects_session_from_another_project(self, client, mock_database, layout):
        mock_database.get_session.return_value = {"id": "s1", "project_id": "other-project"}

        response = client.post(
            "/api/v1/projects/test-project/upload",
            files={"file": ("a.txt", BytesIO(b"x"), "text/plain")},
            data={"session_id": "s1"},
        )

        assert response.status_code == 404
        mock_database.get_worktree_by_session.assert_not_called()

    def test_upload_rejects_worktree_from_another_project(self, client, mock_database, layout):
        mock_database.get_worktree.return_value = {"id": "wt1", "repository_id": "repo-other", "worktree_path": "wt"}
        mock_database.get_git_repository_by_project.return_value = {"id": "repo-mine"}

        response = client.post(
            "/api/v1/projects/test-project/upload",
            files={"file": ("a.txt", BytesIO(b"x"), "text/plain")},
            data={"worktree_id": "wt1"},
        )

        assert response.status_code == 404

    @pytest.fixture
    def shared_session(self, mock_database, temp_dir, monkeypatch):
        """A chat owned by another worker: no local project id, only the shared one."""
        import app.core.config as config
        monkeypatch.setitem(config._runtime_overrides, "workspace_dir", temp_dir)
        row = {"id": "s1", "project_id": None, "project_v2_id": "pv2-shared", "mode": "code"}
        mock_database.get_session.return_value = row
        with patch("app.db.projects_v2.get_project_v2", return_value={"id": "pv2-shared", "origin": "github.com/acme/app"}), \
             patch("app.core.project_resolver.origin_for_legacy_project", return_value="github.com/acme/app") as origin:
            yield row, origin

    def test_upload_for_shared_project_chat_is_staged_for_the_send(self, client, layout, shared_session):
        from app.core import upload_transfer
        project_dir, _ = layout
        row, _ = shared_session

        response = client.post(
            "/api/v1/projects/test-project/upload",
            files={"file": ("a.txt", BytesIO(b"x"), "text/plain")},
            data={"session_id": "s1"},
        )

        assert response.status_code == 200
        body = response.json()
        assert body["sizeFormatted"]
        assert Path(body["full_path"]).parent == upload_transfer.session_upload_dir("s1")
        assert not (project_dir / "uploads").exists()
        upload_transfer.validate_upload_paths([body["full_path"]], row)

    def test_upload_refuses_chat_mode_session_that_could_not_read_it(self, client, layout, shared_session, temp_dir):
        row, _ = shared_session
        row["mode"] = "chat"

        response = client.post(
            "/api/v1/projects/test-project/upload",
            files={"file": ("a.txt", BytesIO(b"x"), "text/plain")},
            data={"session_id": "s1"},
        )

        assert response.status_code == 400
        assert not (temp_dir / "session-uploads").exists()

    def test_upload_rejects_shared_chat_of_a_different_project(self, client, layout, shared_session, temp_dir):
        _, origin = shared_session
        origin.return_value = "github.com/acme/other"

        response = client.post(
            "/api/v1/projects/test-project/upload",
            files={"file": ("a.txt", BytesIO(b"x"), "text/plain")},
            data={"session_id": "s1"},
        )

        assert response.status_code == 404
        assert not (temp_dir / "session-uploads").exists()

    def test_file_list_for_shared_project_chat_uses_this_workers_copy(self, client, layout, shared_session):
        project_dir, _ = layout
        (project_dir / "readme.md").write_text("hello")

        with patch("app.core.project_resolver.resolve_existing_cwd", return_value=None):
            response = client.get("/api/v1/projects/test-project/files", params={"session_id": "s1"})

        assert response.status_code == 200
        assert "readme.md" in response.text

    def test_upload_with_own_session_still_works(self, client, mock_database, layout):
        project_dir, _ = layout
        mock_database.get_session.return_value = {"id": "s1", "project_id": "test-project"}
        mock_database.get_worktree_by_session.return_value = None

        response = client.post(
            "/api/v1/projects/test-project/upload",
            files={"file": ("a.txt", BytesIO(b"x"), "text/plain")},
            data={"session_id": "s1"},
        )

        assert response.status_code == 200
        assert (project_dir / "uploads" / "a.txt").read_bytes() == b"x"


# =============================================================================
# Test Sync Worktrees Endpoint
# =============================================================================

class TestSyncWorktrees:
    """Test POST /api/v1/projects/{project_id}/sync-worktrees endpoint."""

    def test_sync_worktrees_success(self, client, mock_database, sample_project):
        """Should sync worktrees successfully."""
        mock_database.get_project.return_value = sample_project

        mock_result = {
            "is_git_repo": True,
            "active": 2,
            "cleaned_up": []
        }

        mock_wm = MagicMock()
        mock_wm.sync_worktrees_for_project.return_value = mock_result

        with patch.dict("sys.modules", {"app.core.worktree_manager": MagicMock(worktree_manager=mock_wm)}):
            response = client.post("/api/v1/projects/test-project/sync-worktrees")

            assert response.status_code == 200
            data = response.json()
            assert data["is_git_repo"] is True
            assert data["active_worktrees"] == 2
            assert data["cleaned_up"] == []


    def test_sync_worktrees_project_not_found(self, client, mock_database):
        """Missing project returns a safe default, not 404.

        The frontend polls sync-worktrees while loading a chat card, and may hit
        it before the project record exists during startup. The endpoint returns
        WorktreeSyncResponse(is_git_repo=False, ...) with 200 to avoid noisy logs.
        """
        mock_database.get_project.return_value = None

        response = client.post("/api/v1/projects/nonexistent/sync-worktrees")

        assert response.status_code == 200
        data = response.json()
        assert data["is_git_repo"] is False
        assert data["active_worktrees"] == 0
        assert data["cleaned_up"] == []
        assert data["imported"] == 0

    def test_sync_worktrees_access_denied(self, client, mock_database, mock_api_user, sample_project):
        """API user should be denied access to other projects."""
        mock_api_user.return_value = {
            "id": "user-1",
            "project_id": "other-project"
        }
        mock_database.get_project.return_value = sample_project

        response = client.post("/api/v1/projects/test-project/sync-worktrees")

        assert response.status_code == 403
        assert "Access denied" in response.json()["detail"]


# =============================================================================
# Test Access Control
# =============================================================================


# =============================================================================
# Test File Info Details
# =============================================================================


# =============================================================================
# Test Session Sync Agent
# =============================================================================

class TestSyncSessionsAgent:
    """sync-sessions files imports under a real agent; there is no "default"."""

    @pytest.fixture
    def sync(self):
        with patch("app.core.session_sync.session_sync_service") as svc:
            svc.sync_project_sessions.return_value = {"imported_count": 0, "skipped_count": 0, "errors": [], "sessions": []}
            yield svc.sync_project_sessions

    def test_defaults_to_first_agent(self, client, mock_database, sample_project, sync):
        mock_database.get_project.return_value = sample_project
        mock_database.get_all_profiles.return_value = [{"id": "agent-a"}, {"id": "agent-b"}]

        assert client.post("/api/v1/projects/test-project/sync-sessions").status_code == 200
        assert sync.call_args.kwargs["profile_id"] == "agent-a"

    def test_prefers_project_default_agent(self, client, mock_database, sample_project, sync):
        mock_database.get_project.return_value = {**sample_project, "settings": {"default_profile_id": "agent-b"}}
        mock_database.get_profile.return_value = {"id": "agent-b"}

        assert client.post("/api/v1/projects/test-project/sync-sessions").status_code == 200
        assert sync.call_args.kwargs["profile_id"] == "agent-b"

    def test_no_agents_is_a_clear_conflict(self, client, mock_database, sample_project, sync):
        mock_database.get_project.return_value = sample_project
        mock_database.get_all_profiles.return_value = []

        response = client.post("/api/v1/projects/test-project/sync-sessions")

        assert response.status_code == 409
        assert "create an agent" in response.json()["detail"]
        sync.assert_not_called()

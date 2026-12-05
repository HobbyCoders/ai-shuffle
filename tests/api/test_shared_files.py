"""
Comprehensive tests for the shared_files API endpoints.

Tests cover:
- File serving by path (/api/files/by-path)
- File info endpoint (/api/files/info)
- Shared file serving by filename (/api/files/{filename})
- Listing shared files (/api/files/)
- Path safety validation (path traversal prevention)
- File size formatting
- File icon mapping
- MIME type resolution
- Error handling (404, 403)
"""

import pytest
from pathlib import Path
from unittest.mock import patch, MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient


# =============================================================================
# Test fixtures specific to shared_files
# =============================================================================

@pytest.fixture(scope="module")
def files_app():
    """
    Create a minimal FastAPI app with just the shared_files router.
    This avoids loading the full app with its lifespan/migrations.
    """
    from app.api.shared_files import router
    from app.api.auth import require_auth
    app = FastAPI()
    app.include_router(router)
    # Endpoints require auth (Depends(require_auth)); override so the router is
    # reachable in tests without a real session cookie.
    app.dependency_overrides[require_auth] = lambda: "test-session-token"
    return app


@pytest.fixture(scope="function")
def files_client(files_app, temp_dir):
    """
    Create a test client for the shared_files router with mocked settings.
    """
    with patch("app.api.shared_files.settings") as mock_settings:
        mock_settings.effective_workspace_dir = temp_dir
        with TestClient(files_app) as client:
            yield client, temp_dir


# =============================================================================
# Helper function tests (no client needed)
# =============================================================================

class TestIsPathSafe:
    """Test path safety validation to prevent path traversal attacks."""

    def test_path_within_base_is_safe(self, temp_dir):
        """A file inside the base directory should be safe."""
        from app.api.shared_files import is_path_safe

        file_path = temp_dir / "subdir" / "test.txt"
        assert is_path_safe(file_path, temp_dir) is True


    def test_path_traversal_up_is_unsafe(self, temp_dir):
        """Path traversal with .. should be detected as unsafe."""
        from app.api.shared_files import is_path_safe

        # Create a subdir and try to escape
        subdir = temp_dir / "subdir"
        subdir.mkdir(exist_ok=True)
        file_path = subdir / ".." / ".." / "etc" / "passwd"
        assert is_path_safe(file_path, temp_dir) is False


    def test_symbolic_link_within_base(self, temp_dir):
        """Symlink within base should be safe (resolved path)."""
        from app.api.shared_files import is_path_safe

        # Create a real file and symlink to it
        real_file = temp_dir / "real.txt"
        real_file.touch()
        link_path = temp_dir / "link.txt"

        try:
            link_path.symlink_to(real_file)
            assert is_path_safe(link_path, temp_dir) is True
        except OSError:
            # Symlinks may not be available on all platforms
            pytest.skip("Symlinks not available on this platform")


    def test_path_resolve_exception_returns_false(self):
        """Should return False when path resolution raises an exception."""
        from app.api.shared_files import is_path_safe

        # Mock the Path.resolve() to raise a ValueError (or RuntimeError)
        mock_path = MagicMock(spec=Path)
        mock_path.resolve.side_effect = ValueError("Cannot resolve path")

        base_path = Path("/tmp")
        result = is_path_safe(mock_path, base_path)
        assert result is False


# =============================================================================
# API Endpoint Tests with FastAPI TestClient
# =============================================================================

class TestGetFileByPathEndpoint:
    """Test the /api/files/by-path endpoint."""

    def test_get_file_success(self, files_client):
        """Should return file when path is valid and within workspace."""
        client, temp_dir = files_client
        # Create a test file
        test_file = temp_dir / "test.txt"
        test_file.write_text("Hello, World!")

        response = client.get(
            "/api/files/by-path",
            params={"path": str(test_file)}
        )
        assert response.status_code == 200
        assert response.content == b"Hello, World!"
        assert "text/plain" in response.headers.get("content-type", "")


    def test_get_file_outside_workspace(self, files_client):
        """Should return 403 when file is outside workspace."""
        client, temp_dir = files_client

        response = client.get(
            "/api/files/by-path",
            params={"path": "/etc/passwd"}
        )
        assert response.status_code == 403
        assert "outside workspace" in response.json()["detail"].lower()

    def test_get_file_path_traversal(self, files_client):
        """Should block path traversal attempts."""
        client, temp_dir = files_client

        response = client.get(
            "/api/files/by-path",
            params={"path": str(temp_dir / ".." / ".." / "etc" / "passwd")}
        )
        assert response.status_code == 403
        assert "outside workspace" in response.json()["detail"].lower()

    def test_get_file_directory_not_allowed(self, files_client):
        """Should return 404 when path is a directory."""
        client, temp_dir = files_client
        subdir = temp_dir / "subdir"
        subdir.mkdir()

        response = client.get(
            "/api/files/by-path",
            params={"path": str(subdir)}
        )
        assert response.status_code == 404


    def test_get_file_unknown_extension_octet_stream(self, files_client):
        """Should return octet-stream for unknown extensions."""
        client, temp_dir = files_client
        test_file = temp_dir / "binary.xyz"
        test_file.write_bytes(b"\x00\x01\x02\x03")

        response = client.get(
            "/api/files/by-path",
            params={"path": str(test_file)}
        )
        assert response.status_code == 200
        assert "application/octet-stream" in response.headers.get("content-type", "")


class TestGetFileInfoEndpoint:
    """Test the /api/files/info endpoint."""

    def test_get_file_info_success(self, files_client):
        """Should return complete file metadata."""
        client, temp_dir = files_client
        test_file = temp_dir / "document.pdf"
        test_file.write_bytes(b"%PDF-1.4 " + b"x" * 1000)

        response = client.get(
            "/api/files/info",
            params={"path": str(test_file)}
        )
        assert response.status_code == 200
        data = response.json()

        assert data["filename"] == "document.pdf"
        assert data["path"] == str(test_file)
        assert data["size_bytes"] == 1009
        assert "size_formatted" in data
        assert data["extension"] == "pdf"
        assert data["mime_type"] == "application/pdf"
        assert data["icon"] == "📄"
        assert "created_at" in data
        assert "modified_at" in data
        assert "download_url" in data


    def test_get_file_info_outside_workspace(self, files_client):
        """Should return 403 for files outside workspace."""
        client, temp_dir = files_client

        response = client.get(
            "/api/files/info",
            params={"path": "/etc/passwd"}
        )
        assert response.status_code == 403

    def test_get_file_info_download_url(self, files_client):
        """Should include valid download URL."""
        client, temp_dir = files_client
        test_file = temp_dir / "test.txt"
        test_file.write_text("content")

        response = client.get(
            "/api/files/info",
            params={"path": str(test_file)}
        )
        assert response.status_code == 200
        data = response.json()
        assert "/api/files/by-path" in data["download_url"]
        assert str(test_file) in data["download_url"]


class TestProjectFileServing:
    """Files in registered project/worktree directories must be servable.

    Regression: chat download links to project files got 403
    "Access denied: file is outside workspace" because only the workspace
    root was checked. Projects in local mode live anywhere on disk.
    """

    @pytest.fixture
    def project_client(self, files_app, temp_dir):
        """Client whose DB layer reports one project at an arbitrary path."""
        project_dir = temp_dir.parent / "fake-project-checkout"
        project_dir.mkdir(exist_ok=True)
        (project_dir / "artifact.txt").write_text("from project")

        worktree_dir = temp_dir.parent / "fake-worktree-checkout"
        worktree_dir.mkdir(exist_ok=True)
        (worktree_dir / "wt-file.txt").write_text("from worktree")

        from app.api.common import reset_served_roots_cache
        reset_served_roots_cache()

        with patch("app.api.shared_files.settings") as mock_settings, \
             patch("app.api.common.database") as mock_db:
            mock_settings.effective_workspace_dir = temp_dir
            mock_db.get_all_projects.return_value = [{"id": "p1", "path": str(project_dir)}]
            mock_db.get_all_git_repositories.return_value = [{"id": "r1"}]
            mock_db.get_worktrees_for_repository.return_value = [
                {"id": "w1", "worktree_path": str(worktree_dir)}
            ]
            with TestClient(files_app) as client:
                yield client, temp_dir, project_dir, worktree_dir

            from app.api.common import reset_served_roots_cache
            reset_served_roots_cache()

    def test_by_path_serves_project_file(self, project_client):
        """A file inside a registered project dir should download, not 403."""
        client, temp_dir, project_dir, _ = project_client
        response = client.get("/api/files/by-path", params={"path": str(project_dir / "artifact.txt")})
        assert response.status_code == 200
        assert response.content == b"from project"

    def test_by_path_serves_worktree_file(self, project_client):
        """A file inside a registered worktree dir should download, not 403."""
        client, temp_dir, _, worktree_dir = project_client
        response = client.get("/api/files/by-path", params={"path": str(worktree_dir / "wt-file.txt")})
        assert response.status_code == 200
        assert response.content == b"from worktree"

    def test_by_path_still_rejects_unknown_paths(self, project_client):
        """Paths under no registered root must still 403."""
        client, temp_dir, _, _ = project_client
        response = client.get("/api/files/by-path", params={"path": "C:/Windows/system32/drivers/etc/hosts"})
        assert response.status_code == 403

        response = client.get("/api/files/by-path", params={"path": str(temp_dir.parent / "not-registered" / "x.txt")})
        assert response.status_code == 403


class TestGetSharedFileEndpoint:
    """Test the /api/files/{filename} endpoint."""

    def test_get_shared_file_success(self, files_client):
        """Should serve files from shared-files directory."""
        client, temp_dir = files_client
        shared_dir = temp_dir / "shared-files"
        shared_dir.mkdir()
        test_file = shared_dir / "report.pdf"
        test_file.write_bytes(b"%PDF-1.4 content")

        response = client.get("/api/files/report.pdf")
        assert response.status_code == 200
        assert "application/pdf" in response.headers.get("content-type", "")


    def test_get_shared_file_path_traversal_dotdot(self, files_client):
        """Should block path traversal with .. (via route not matching)."""
        client, temp_dir = files_client
        shared_dir = temp_dir / "shared-files"
        shared_dir.mkdir()

        # URL-encoded slashes create multi-segment paths that don't match /{filename}
        # FastAPI returns 404 because no route matches
        response = client.get("/api/files/..%2F..%2Fetc%2Fpasswd")
        assert response.status_code == 404


    def test_get_shared_file_path_traversal_backslash(self, files_client):
        """Should block path traversal with backslashes."""
        client, temp_dir = files_client
        shared_dir = temp_dir / "shared-files"
        shared_dir.mkdir()

        # Backslashes in filenames are rejected by the endpoint's validation
        response = client.get("/api/files/subdir%5Cfile.txt")
        assert response.status_code == 400
        assert "Invalid filename" in response.json()["detail"]


class TestListSharedFilesEndpoint:
    """Test the /api/files/ endpoint for listing files."""

    def test_list_shared_files_success(self, files_client):
        """Should list all files in shared-files directory."""
        client, temp_dir = files_client
        shared_dir = temp_dir / "shared-files"
        shared_dir.mkdir()

        # Create some test files
        (shared_dir / "file1.txt").write_text("content1")
        (shared_dir / "file2.pdf").write_bytes(b"%PDF content")
        (shared_dir / "file3.json").write_text('{"data": true}')

        response = client.get("/api/files/")
        assert response.status_code == 200
        data = response.json()

        assert "files" in data
        assert "directory" in data
        assert len(data["files"]) == 3

        filenames = [f["filename"] for f in data["files"]]
        assert "file1.txt" in filenames
        assert "file2.pdf" in filenames
        assert "file3.json" in filenames


    def test_list_shared_files_excludes_directories(self, files_client):
        """Should only list files, not subdirectories."""
        client, temp_dir = files_client
        shared_dir = temp_dir / "shared-files"
        shared_dir.mkdir()

        # Create a file and a subdirectory
        (shared_dir / "file.txt").write_text("content")
        (shared_dir / "subdir").mkdir()

        response = client.get("/api/files/")
        assert response.status_code == 200
        data = response.json()

        # Should only have the file
        assert len(data["files"]) == 1
        assert data["files"][0]["filename"] == "file.txt"


    def test_list_shared_files_correct_urls(self, files_client):
        """Should include correct download URLs."""
        client, temp_dir = files_client
        shared_dir = temp_dir / "shared-files"
        shared_dir.mkdir()
        (shared_dir / "report.pdf").write_bytes(b"content")

        response = client.get("/api/files/")
        assert response.status_code == 200
        data = response.json()

        file_data = data["files"][0]
        assert file_data["url"] == "/api/files/report.pdf"


# =============================================================================
# Edge Cases and Special Scenarios
# =============================================================================

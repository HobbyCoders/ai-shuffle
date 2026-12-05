"""
Comprehensive tests for the generated_videos API endpoints.

Tests cover:
- Video serving by path (/api/generated-videos/by-path)
- Video serving by filename (/api/generated-videos/{filename})
- Listing generated videos (/api/generated-videos/)
- Path safety validation (path traversal prevention)
- Video extension validation
- MIME type resolution
- Error handling (400, 403, 404)
- Security checks for generated-videos directory requirement
"""

import pytest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.responses import FileResponse


# =============================================================================
# Helper function tests (no client needed)
# =============================================================================

class TestIsPathSafe:
    """Test path safety validation to prevent path traversal attacks."""

    def test_path_within_base_is_safe(self, temp_dir):
        """A file inside the base directory should be safe."""
        from app.api.generated_videos import is_path_safe

        file_path = temp_dir / "subdir" / "video.mp4"
        assert is_path_safe(file_path, temp_dir) is True


    def test_path_traversal_up_is_unsafe(self, temp_dir):
        """Path traversal with .. should be detected as unsafe."""
        from app.api.generated_videos import is_path_safe

        # Create a subdir and try to escape
        subdir = temp_dir / "subdir"
        subdir.mkdir(exist_ok=True)
        file_path = subdir / ".." / ".." / "etc" / "passwd"
        assert is_path_safe(file_path, temp_dir) is False


    def test_symbolic_link_within_base(self, temp_dir):
        """Symlink within base should be safe (resolved path)."""
        from app.api.generated_videos import is_path_safe

        # Create a real file and symlink to it
        real_file = temp_dir / "real.mp4"
        real_file.touch()
        link_path = temp_dir / "link.mp4"

        try:
            link_path.symlink_to(real_file)
            assert is_path_safe(link_path, temp_dir) is True
        except OSError:
            # Symlinks may not be available on all platforms
            pytest.skip("Symlinks not available on this platform")


    def test_exception_in_resolve_returns_false(self):
        """Exceptions during path resolution should return False."""
        from app.api.generated_videos import is_path_safe

        # Mock Path.resolve() to raise an exception
        with patch.object(Path, 'resolve', side_effect=RuntimeError("Mock error")):
            result = is_path_safe(Path("/some/path"), Path("/base"))
            assert result is False


# =============================================================================
# API Endpoint Tests - Direct function calls
# =============================================================================

class TestGetVideoByPathEndpoint:
    """Test the /api/generated-videos/by-path endpoint."""

    @pytest.mark.asyncio
    async def test_get_video_success(self, temp_dir):
        """Should return FileResponse when path is valid and within workspace."""
        from app.api.generated_videos import get_video_by_path

        # Create a test video file in generated-videos directory
        gen_videos_dir = temp_dir / "generated-videos"
        gen_videos_dir.mkdir()
        test_file = gen_videos_dir / "video.mp4"
        test_file.write_bytes(b"\x00\x00\x00\x1c" + b"ftyp" + b"\x00" * 100)

        with patch("app.api.generated_videos.settings") as mock_settings:
            mock_settings.effective_workspace_dir = temp_dir

            response = await get_video_by_path(path=str(test_file))
            assert isinstance(response, FileResponse)
            assert response.media_type == "video/mp4"

    @pytest.mark.asyncio
    async def test_get_video_invalid_extension(self, temp_dir):
        """Should raise 400 for invalid file extension."""
        from app.api.generated_videos import get_video_by_path

        gen_videos_dir = temp_dir / "generated-videos"
        gen_videos_dir.mkdir()
        test_file = gen_videos_dir / "document.txt"
        test_file.write_text("not a video")

        with patch("app.api.generated_videos.settings") as mock_settings:
            mock_settings.effective_workspace_dir = temp_dir

            with pytest.raises(HTTPException) as exc_info:
                await get_video_by_path(path=str(test_file))
            assert exc_info.value.status_code == 400
            assert "Invalid file type" in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_get_video_outside_workspace(self, temp_dir):
        """Should raise 403 when file is outside workspace."""
        from app.api.generated_videos import get_video_by_path

        with patch("app.api.generated_videos.settings") as mock_settings:
            mock_settings.effective_workspace_dir = temp_dir

            with pytest.raises(HTTPException) as exc_info:
                await get_video_by_path(path="/etc/passwd.mp4")
            assert exc_info.value.status_code == 403
            assert "outside workspace" in exc_info.value.detail.lower()


    @pytest.mark.asyncio
    async def test_get_video_not_in_generated_videos_dir(self, temp_dir):
        """Should raise 403 when file is not in generated-videos directory."""
        from app.api.generated_videos import get_video_by_path

        # Create a file directly in workspace (not in generated-videos)
        test_file = temp_dir / "video.mp4"
        test_file.write_bytes(b"\x00\x00\x00\x1c" + b"ftyp" + b"\x00" * 100)

        with patch("app.api.generated_videos.settings") as mock_settings:
            mock_settings.effective_workspace_dir = temp_dir

            with pytest.raises(HTTPException) as exc_info:
                await get_video_by_path(path=str(test_file))
            assert exc_info.value.status_code == 403
            assert "not a generated video" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_get_video_not_found(self, temp_dir):
        """Should raise 404 when video file doesn't exist."""
        from app.api.generated_videos import get_video_by_path

        gen_videos_dir = temp_dir / "generated-videos"
        gen_videos_dir.mkdir()

        with patch("app.api.generated_videos.settings") as mock_settings:
            mock_settings.effective_workspace_dir = temp_dir

            with pytest.raises(HTTPException) as exc_info:
                await get_video_by_path(path=str(gen_videos_dir / "nonexistent.mp4"))
            assert exc_info.value.status_code == 404
            assert "not found" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_get_video_directory_not_allowed(self, temp_dir):
        """Should raise 404 when path is a directory."""
        from app.api.generated_videos import get_video_by_path

        gen_videos_dir = temp_dir / "generated-videos"
        gen_videos_dir.mkdir()
        subdir = gen_videos_dir / "subdir.mp4"  # Directory with video-like name
        subdir.mkdir()

        with patch("app.api.generated_videos.settings") as mock_settings:
            mock_settings.effective_workspace_dir = temp_dir

            with pytest.raises(HTTPException) as exc_info:
                await get_video_by_path(path=str(subdir))
            assert exc_info.value.status_code == 404
            assert "not found" in exc_info.value.detail.lower()


    @pytest.mark.asyncio
    async def test_get_video_nested_generated_videos_dir(self, temp_dir):
        """Should work with generated-videos in a nested project directory."""
        from app.api.generated_videos import get_video_by_path

        # Create nested structure: workspace/project/generated-videos/video.mp4
        project_dir = temp_dir / "project"
        project_dir.mkdir()
        gen_videos_dir = project_dir / "generated-videos"
        gen_videos_dir.mkdir()
        test_file = gen_videos_dir / "video.mp4"
        test_file.write_bytes(b"\x00\x00\x00\x1c" + b"ftyp" + b"\x00" * 100)

        with patch("app.api.generated_videos.settings") as mock_settings:
            mock_settings.effective_workspace_dir = temp_dir

            response = await get_video_by_path(path=str(test_file))
            assert isinstance(response, FileResponse)
            assert response.media_type == "video/mp4"


class TestGetGeneratedVideoEndpoint:
    """Test the /api/generated-videos/{filename} endpoint."""

    @pytest.mark.asyncio
    async def test_get_video_by_filename_success(self, temp_dir):
        """Should serve video from generated-videos directory."""
        from app.api.generated_videos import get_generated_video

        gen_videos_dir = temp_dir / "generated-videos"
        gen_videos_dir.mkdir()
        test_file = gen_videos_dir / "animation.mp4"
        test_file.write_bytes(b"\x00\x00\x00\x1c" + b"ftyp" + b"\x00" * 100)

        with patch("app.api.generated_videos.settings") as mock_settings:
            mock_settings.effective_workspace_dir = temp_dir

            response = await get_generated_video(filename="animation.mp4")
            assert isinstance(response, FileResponse)
            assert response.media_type == "video/mp4"

    @pytest.mark.asyncio
    async def test_get_video_by_filename_not_found(self, temp_dir):
        """Should raise 404 when video doesn't exist."""
        from app.api.generated_videos import get_generated_video

        gen_videos_dir = temp_dir / "generated-videos"
        gen_videos_dir.mkdir()

        with patch("app.api.generated_videos.settings") as mock_settings:
            mock_settings.effective_workspace_dir = temp_dir

            with pytest.raises(HTTPException) as exc_info:
                await get_generated_video(filename="nonexistent.mp4")
            assert exc_info.value.status_code == 404
            assert "not found" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_get_video_by_filename_invalid_extension(self, temp_dir):
        """Should raise 400 for non-video extension."""
        from app.api.generated_videos import get_generated_video

        gen_videos_dir = temp_dir / "generated-videos"
        gen_videos_dir.mkdir()
        test_file = gen_videos_dir / "file.txt"
        test_file.write_text("not a video")

        with patch("app.api.generated_videos.settings") as mock_settings:
            mock_settings.effective_workspace_dir = temp_dir

            with pytest.raises(HTTPException) as exc_info:
                await get_generated_video(filename="file.txt")
            assert exc_info.value.status_code == 400
            assert "Invalid file type" in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_get_video_path_traversal_dotdot(self, temp_dir):
        """Should block path traversal with .."""
        from app.api.generated_videos import get_generated_video

        gen_videos_dir = temp_dir / "generated-videos"
        gen_videos_dir.mkdir()

        with patch("app.api.generated_videos.settings") as mock_settings:
            mock_settings.effective_workspace_dir = temp_dir

            with pytest.raises(HTTPException) as exc_info:
                await get_generated_video(filename="../../../etc/passwd.mp4")
            assert exc_info.value.status_code == 400
            assert "Invalid filename" in exc_info.value.detail


    @pytest.mark.asyncio
    async def test_get_video_path_traversal_backslash(self, temp_dir):
        """Should block path traversal with backslashes."""
        from app.api.generated_videos import get_generated_video

        gen_videos_dir = temp_dir / "generated-videos"
        gen_videos_dir.mkdir()

        with patch("app.api.generated_videos.settings") as mock_settings:
            mock_settings.effective_workspace_dir = temp_dir

            with pytest.raises(HTTPException) as exc_info:
                await get_generated_video(filename="subdir\\video.mp4")
            assert exc_info.value.status_code == 400
            assert "Invalid filename" in exc_info.value.detail


class TestListGeneratedVideosEndpoint:
    """Test the /api/generated-videos/ endpoint."""


    @pytest.mark.asyncio
    async def test_list_videos_directory_not_exists(self, temp_dir):
        """Should return empty list when generated-videos directory doesn't exist."""
        from app.api.generated_videos import list_generated_videos

        with patch("app.api.generated_videos.settings") as mock_settings:
            mock_settings.effective_workspace_dir = temp_dir

            result = await list_generated_videos()
            # No "directory" field is returned when the directory is absent.
            assert result["videos"] == []

    @pytest.mark.asyncio
    async def test_list_videos_with_files(self, temp_dir):
        """Should list all video files with metadata."""
        from app.api.generated_videos import list_generated_videos

        gen_videos_dir = temp_dir / "generated-videos"
        gen_videos_dir.mkdir()

        # Create test video files
        video1 = gen_videos_dir / "video1.mp4"
        video1.write_bytes(b"\x00" * 1000)
        video2 = gen_videos_dir / "video2.webm"
        video2.write_bytes(b"\x00" * 2000)

        with patch("app.api.generated_videos.settings") as mock_settings:
            mock_settings.effective_workspace_dir = temp_dir

            result = await list_generated_videos()
            assert len(result["videos"]) == 2

            # Verify video metadata structure
            for video in result["videos"]:
                assert "filename" in video
                assert "url" in video
                # per-image "path" was dropped from the payload; consumers use "url".
                assert "size_bytes" in video
                assert "created_at" in video
                assert video["filename"] in ["video1.mp4", "video2.webm"]

    @pytest.mark.asyncio
    async def test_list_videos_filters_non_video_files(self, temp_dir):
        """Should only list video files, not other file types."""
        from app.api.generated_videos import list_generated_videos

        gen_videos_dir = temp_dir / "generated-videos"
        gen_videos_dir.mkdir()

        # Create video and non-video files
        video = gen_videos_dir / "video.mp4"
        video.write_bytes(b"\x00" * 1000)
        text_file = gen_videos_dir / "readme.txt"
        text_file.write_text("readme")
        py_file = gen_videos_dir / "script.py"
        py_file.write_text("print('hello')")

        with patch("app.api.generated_videos.settings") as mock_settings:
            mock_settings.effective_workspace_dir = temp_dir

            result = await list_generated_videos()
            assert len(result["videos"]) == 1
            assert result["videos"][0]["filename"] == "video.mp4"


    @pytest.mark.asyncio
    async def test_list_videos_url_format(self, temp_dir):
        """Should include correct URL format for each video."""
        from app.api.generated_videos import list_generated_videos

        gen_videos_dir = temp_dir / "generated-videos"
        gen_videos_dir.mkdir()
        video = gen_videos_dir / "test.mp4"
        video.write_bytes(b"\x00" * 100)

        with patch("app.api.generated_videos.settings") as mock_settings:
            mock_settings.effective_workspace_dir = temp_dir

            result = await list_generated_videos()
            assert len(result["videos"]) == 1
            assert result["videos"][0]["url"] == "/api/generated-videos/test.mp4"


class TestRouterConfiguration:
    """Test router configuration and module imports."""

    def test_router_prefix(self):
        """Router should have correct prefix."""
        from app.api.generated_videos import router
        assert router.prefix == "/api/generated-videos"

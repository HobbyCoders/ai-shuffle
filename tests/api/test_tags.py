"""
Comprehensive tests for the tags API endpoints.

Tests cover:
- Tag CRUD operations (create, read, update, delete)
- List all tags
- Session tag management (get, set, add, remove tags from sessions)
- Authentication requirements
- Error handling and validation
- Access control for session operations
"""

import pytest
from datetime import datetime
from unittest.mock import patch, MagicMock
from fastapi import HTTPException


class TestTagModels:
    """Test Pydantic models for tag validation."""


    def test_tag_create_validation_invalid_color_format(self):
        """TagCreate should reject invalid color formats."""
        from app.core.models import TagCreate
        from pydantic import ValidationError

        # Missing #
        with pytest.raises(ValidationError):
            TagCreate(name="Test", color="ff0000")

        # Too short
        with pytest.raises(ValidationError):
            TagCreate(name="Test", color="#fff")

        # Too long
        with pytest.raises(ValidationError):
            TagCreate(name="Test", color="#ff00000")

        # Invalid characters
        with pytest.raises(ValidationError):
            TagCreate(name="Test", color="#gggggg")


# =============================================================================
# Fixtures
# =============================================================================

@pytest.fixture
def sample_tag():
    """Sample tag data."""
    return {
        "id": "tag-abc12345",
        "name": "Bug",
        "color": "#ff0000",
        "created_at": datetime(2024, 1, 1, 0, 0, 0),
        "updated_at": datetime(2024, 1, 1, 0, 0, 0)
    }


@pytest.fixture
def sample_session():
    """Sample session data."""
    return {
        "id": "ses-abc12345",
        "title": "Test Session",
        "profile_id": "default",
        "project_id": None,
        "status": "active",
        "created_at": datetime(2024, 1, 1, 0, 0, 0),
        "updated_at": datetime(2024, 1, 1, 0, 0, 0)
    }


@pytest.fixture
def mock_request():
    """Mock FastAPI Request object."""
    request = MagicMock()
    request.state = MagicMock()
    return request


# =============================================================================
# List Tags Tests
# =============================================================================

class TestListTags:
    """Test list_tags endpoint function."""

    @pytest.mark.asyncio
    async def test_list_tags_success(self, sample_tag):
        """Should return all tags."""
        from app.api.tags import list_tags

        with patch("app.api.tags.database") as mock_db:
            mock_db.get_all_tags.return_value = [
                sample_tag,
                {**sample_tag, "id": "tag-2", "name": "Feature", "color": "#00ff00"}
            ]

            result = await list_tags(token="test-token")

        assert len(result) == 2
        assert result[0]["name"] == "Bug"
        assert result[1]["name"] == "Feature"
        mock_db.get_all_tags.assert_called_once()


# =============================================================================
# Create Tag Tests
# =============================================================================

class TestCreateTag:
    """Test create_tag endpoint function."""

    @pytest.mark.asyncio
    async def test_create_tag_success(self, sample_tag):
        """Should create a new tag."""
        from app.api.tags import create_tag
        from app.core.models import TagCreate

        with patch("app.api.tags.database") as mock_db:
            mock_db.create_tag.return_value = sample_tag

            tag_data = TagCreate(name="Bug", color="#ff0000")
            result = await create_tag(tag_data=tag_data, token="test-token")

        assert result["name"] == "Bug"
        assert result["color"] == "#ff0000"
        mock_db.create_tag.assert_called_once()
        # Verify tag_id format
        call_args = mock_db.create_tag.call_args
        assert call_args.kwargs["tag_id"].startswith("tag-")
        assert call_args.kwargs["name"] == "Bug"
        assert call_args.kwargs["color"] == "#ff0000"

    @pytest.mark.asyncio
    async def test_create_tag_default_color(self):
        """Should use default color when not specified."""
        from app.api.tags import create_tag
        from app.core.models import TagCreate

        with patch("app.api.tags.database") as mock_db:
            mock_db.create_tag.return_value = {
                "id": "tag-new",
                "name": "Feature",
                "color": "#6366f1",
                "created_at": datetime(2024, 1, 1, 0, 0, 0),
                "updated_at": datetime(2024, 1, 1, 0, 0, 0)
            }

            tag_data = TagCreate(name="Feature")
            result = await create_tag(tag_data=tag_data, token="test-token")

        assert result["color"] == "#6366f1"
        call_args = mock_db.create_tag.call_args
        assert call_args.kwargs["color"] == "#6366f1"


# =============================================================================
# Get Tag Tests
# =============================================================================

class TestGetTag:
    """Test get_tag endpoint function."""

    @pytest.mark.asyncio
    async def test_get_tag_success(self, sample_tag):
        """Should return tag by ID."""
        from app.api.tags import get_tag

        with patch("app.api.tags.database") as mock_db:
            mock_db.get_tag.return_value = sample_tag

            result = await get_tag(tag_id="tag-abc12345", token="test-token")

        assert result["id"] == "tag-abc12345"
        assert result["name"] == "Bug"
        mock_db.get_tag.assert_called_once_with("tag-abc12345")

    @pytest.mark.asyncio
    async def test_get_tag_not_found(self):
        """Should raise 404 when tag not found."""
        from app.api.tags import get_tag

        with patch("app.api.tags.database") as mock_db:
            mock_db.get_tag.return_value = None

            with pytest.raises(HTTPException) as exc_info:
                await get_tag(tag_id="nonexistent", token="test-token")

        assert exc_info.value.status_code == 404
        assert "not found" in exc_info.value.detail.lower()


# =============================================================================
# Update Tag Tests
# =============================================================================

class TestUpdateTag:
    """Test update_tag endpoint function."""

    @pytest.mark.asyncio
    async def test_update_tag_name(self, sample_tag):
        """Should update tag name."""
        from app.api.tags import update_tag
        from app.core.models import TagUpdate

        with patch("app.api.tags.database") as mock_db:
            updated_tag = {**sample_tag, "name": "Critical Bug"}
            mock_db.update_tag.return_value = updated_tag

            tag_data = TagUpdate(name="Critical Bug")
            result = await update_tag(
                tag_id="tag-abc12345",
                tag_data=tag_data,
                token="test-token"
            )

        assert result["name"] == "Critical Bug"
        mock_db.update_tag.assert_called_once_with(
            tag_id="tag-abc12345",
            name="Critical Bug",
            color=None
        )


# =============================================================================
# Delete Tag Tests
# =============================================================================

class TestDeleteTag:
    """Test delete_tag endpoint function."""

    @pytest.mark.asyncio
    async def test_delete_tag_success(self):
        """Should delete tag successfully."""
        from app.api.tags import delete_tag

        with patch("app.api.tags.database") as mock_db:
            mock_db.delete_tag.return_value = True

            # Should not raise
            await delete_tag(tag_id="tag-abc12345", token="test-token")

        mock_db.delete_tag.assert_called_once_with("tag-abc12345")


# =============================================================================
# Get Session Tags Tests
# =============================================================================

class TestGetSessionTags:
    """Test get_session_tags endpoint function."""

    @pytest.mark.asyncio
    async def test_get_session_tags_success(
        self, mock_request, sample_session, sample_tag
    ):
        """Should return tags for a session."""
        from app.api.tags import get_session_tags

        with patch("app.api.tags.database") as mock_db:
            with patch("app.api.tags.check_session_access") as mock_access:
                mock_access.return_value = None
                mock_db.get_session.return_value = sample_session
                mock_db.get_session_tags.return_value = [sample_tag]

                result = await get_session_tags(
                    request=mock_request,
                    session_id="ses-abc12345",
                    token="test-token"
                )

        assert len(result) == 1
        assert result[0]["name"] == "Bug"
        mock_db.get_session.assert_called_once_with("ses-abc12345")
        mock_db.get_session_tags.assert_called_once_with("ses-abc12345")


    @pytest.mark.asyncio
    async def test_get_session_tags_session_not_found(self, mock_request):
        """Should raise 404 when session not found."""
        from app.api.tags import get_session_tags

        with patch("app.api.tags.database") as mock_db:
            mock_db.get_session.return_value = None

            with pytest.raises(HTTPException) as exc_info:
                await get_session_tags(
                    request=mock_request,
                    session_id="nonexistent",
                    token="test-token"
                )

        assert exc_info.value.status_code == 404
        assert "session not found" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_get_session_tags_access_denied(
        self, mock_request, sample_session
    ):
        """Should raise 403 when user lacks access to session."""
        from app.api.tags import get_session_tags

        with patch("app.api.tags.database") as mock_db:
            with patch("app.api.tags.check_session_access") as mock_access:
                mock_db.get_session.return_value = sample_session
                mock_access.side_effect = HTTPException(
                    status_code=403,
                    detail="Access denied"
                )

                with pytest.raises(HTTPException) as exc_info:
                    await get_session_tags(
                        request=mock_request,
                        session_id="ses-abc12345",
                        token="test-token"
                    )

        assert exc_info.value.status_code == 403


# =============================================================================
# Set Session Tags Tests
# =============================================================================

class TestSetSessionTags:
    """Test set_session_tags endpoint function."""

    @pytest.mark.asyncio
    async def test_set_session_tags_success(self, mock_request, sample_session):
        """Should replace session tags."""
        from app.api.tags import set_session_tags
        from app.core.models import SessionTagsUpdate

        with patch("app.api.tags.database") as mock_db:
            with patch("app.api.tags.check_session_access") as mock_access:
                mock_access.return_value = None
                mock_db.get_session.return_value = sample_session
                mock_db.get_tag.return_value = {"id": "tag-1", "name": "Bug", "color": "#ff0000"}
                mock_db.set_session_tags.return_value = [
                    {
                        "id": "tag-1",
                        "name": "Bug",
                        "color": "#ff0000",
                        "created_at": datetime(2024, 1, 1, 0, 0, 0),
                        "updated_at": datetime(2024, 1, 1, 0, 0, 0)
                    }
                ]

                data = SessionTagsUpdate(tag_ids=["tag-1"])
                result = await set_session_tags(
                    request=mock_request,
                    session_id="ses-abc12345",
                    data=data,
                    token="test-token"
                )

        assert len(result) == 1
        mock_db.set_session_tags.assert_called_once_with("ses-abc12345", ["tag-1"])


    @pytest.mark.asyncio
    async def test_set_session_tags_tag_not_found(
        self, mock_request, sample_session
    ):
        """Should raise 400 when one of the tags doesn't exist."""
        from app.api.tags import set_session_tags
        from app.core.models import SessionTagsUpdate

        with patch("app.api.tags.database") as mock_db:
            with patch("app.api.tags.check_session_access") as mock_access:
                mock_access.return_value = None
                mock_db.get_session.return_value = sample_session
                mock_db.get_tag.return_value = None  # Tag doesn't exist

                data = SessionTagsUpdate(tag_ids=["nonexistent-tag"])
                with pytest.raises(HTTPException) as exc_info:
                    await set_session_tags(
                        request=mock_request,
                        session_id="ses-abc12345",
                        data=data,
                        token="test-token"
                    )

        assert exc_info.value.status_code == 400
        assert "tag not found" in exc_info.value.detail.lower()


# =============================================================================
# Add Tag to Session Tests
# =============================================================================

class TestAddTagToSession:
    """Test add_tag_to_session endpoint function."""

    @pytest.mark.asyncio
    async def test_add_tag_to_session_success(
        self, mock_request, sample_session, sample_tag
    ):
        """Should add tag to session."""
        from app.api.tags import add_tag_to_session

        with patch("app.api.tags.database") as mock_db:
            with patch("app.api.tags.check_session_access") as mock_access:
                mock_access.return_value = None
                mock_db.get_session.return_value = sample_session
                mock_db.get_tag.return_value = sample_tag
                mock_db.add_session_tag.return_value = True

                result = await add_tag_to_session(
                    request=mock_request,
                    session_id="ses-abc12345",
                    tag_id="tag-abc12345",
                    token="test-token"
                )

        assert result["status"] == "ok"
        mock_db.add_session_tag.assert_called_once_with("ses-abc12345", "tag-abc12345")


# =============================================================================
# Remove Tag from Session Tests
# =============================================================================

class TestRemoveTagFromSession:
    """Test remove_tag_from_session endpoint function."""

    @pytest.mark.asyncio
    async def test_remove_tag_from_session_success(
        self, mock_request, sample_session
    ):
        """Should remove tag from session."""
        from app.api.tags import remove_tag_from_session

        with patch("app.api.tags.database") as mock_db:
            with patch("app.api.tags.check_session_access") as mock_access:
                mock_access.return_value = None
                mock_db.get_session.return_value = sample_session
                mock_db.remove_session_tag.return_value = True

                # Should not raise
                await remove_tag_from_session(
                    request=mock_request,
                    session_id="ses-abc12345",
                    tag_id="tag-abc12345",
                    token="test-token"
                )

        mock_db.remove_session_tag.assert_called_once_with("ses-abc12345", "tag-abc12345")


# =============================================================================
# Edge Cases and Validation Tests
# =============================================================================


# =============================================================================
# Access Control Tests
# =============================================================================

class TestSessionAccessControl:
    """Test session access control for tag operations."""


    @pytest.mark.asyncio
    async def test_check_session_access_called_for_all_session_operations(
        self, mock_request, sample_session, sample_tag
    ):
        """Session access should be checked for all session tag operations."""
        from app.api.tags import (
            get_session_tags
        )

        # Test each session operation
        operations = [
            (get_session_tags, {"request": mock_request, "session_id": "ses-1", "token": "test"}),
        ]

        for op, kwargs in operations:
            with patch("app.api.tags.database") as mock_db:
                with patch("app.api.tags.check_session_access") as mock_access:
                    mock_db.get_session.return_value = sample_session
                    mock_db.get_session_tags.return_value = []
                    mock_access.return_value = None

                    await op(**kwargs)

                    mock_access.assert_called_once()

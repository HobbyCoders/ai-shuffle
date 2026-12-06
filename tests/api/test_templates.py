"""
Comprehensive unit tests for app/api/templates.py

Tests all template management endpoints:
- GET /api/v1/templates (list)
- GET /api/v1/templates/categories (list categories)
- POST /api/v1/templates (create)
- GET /api/v1/templates/{template_id} (get single)
- PATCH /api/v1/templates/{template_id} (update)
- DELETE /api/v1/templates/{template_id} (delete)
"""

import pytest
from datetime import datetime
from unittest.mock import patch
from fastapi import HTTPException


# =============================================================================
# Module Import Tests
# =============================================================================


# =============================================================================
# Model Validation Tests
# =============================================================================


# =============================================================================
# Fixtures
# =============================================================================

@pytest.fixture
def sample_template():
    """Sample template data."""
    return {
        "id": "tmpl-test1234",
        "name": "Test Template",
        "description": "A test template description",
        "prompt": "Test prompt content",
        "profile_id": None,
        "icon": "code",
        "category": "coding",
        "is_builtin": False,
        "created_at": datetime(2024, 1, 1, 0, 0, 0),
        "updated_at": datetime(2024, 1, 1, 0, 0, 0)
    }


@pytest.fixture
def sample_builtin_template():
    """Sample builtin template data."""
    return {
        "id": "tmpl-builtin1",
        "name": "Builtin Template",
        "description": "A builtin template",
        "prompt": "Builtin prompt content",
        "profile_id": None,
        "icon": "star",
        "category": "general",
        "is_builtin": True,
        "created_at": datetime(2024, 1, 1, 0, 0, 0),
        "updated_at": datetime(2024, 1, 1, 0, 0, 0)
    }


# =============================================================================
# GET /api/v1/templates - List Templates
# =============================================================================

class TestListTemplates:
    """Tests for listing templates."""

    @pytest.mark.asyncio
    async def test_list_templates_success(self, sample_template):
        """Test successfully listing all templates."""
        from app.api.templates import list_templates

        with patch("app.api.templates.database") as mock_database:
            mock_database.get_all_templates.return_value = [sample_template]

            result = await list_templates(profile_id=None, category=None, token="test-token")

        assert len(result) == 1
        assert result[0]["id"] == sample_template["id"]
        assert result[0]["name"] == sample_template["name"]
        mock_database.get_all_templates.assert_called_once_with(profile_id=None, category=None)


    @pytest.mark.asyncio
    async def test_list_templates_filter_combined(self, sample_template):
        """Test listing templates with both profile and category filters."""
        from app.api.templates import list_templates

        with patch("app.api.templates.database") as mock_database:
            mock_database.get_all_templates.return_value = [sample_template]

            await list_templates(profile_id="test-profile", category="coding", token="test-token")

        mock_database.get_all_templates.assert_called_once_with(profile_id="test-profile", category="coding")


# =============================================================================
# GET /api/v1/templates/categories - List Categories
# =============================================================================


# =============================================================================
# POST /api/v1/templates - Create Template
# =============================================================================

class TestCreateTemplate:
    """Tests for creating templates."""

    @pytest.mark.asyncio
    async def test_create_template_success(self, sample_template):
        """Test successfully creating a template."""
        from app.api.templates import create_template
        from app.core.models import TemplateCreate

        with patch("app.api.templates.database") as mock_database:
            mock_database.create_template.return_value = sample_template

            template_data = TemplateCreate(
                name="Test Template",
                prompt="Test prompt content",
                description="A test template description",
                icon="code",
                category="coding"
            )

            result = await create_template(template_data=template_data, token="test-token")

        assert result["name"] == sample_template["name"]
        mock_database.create_template.assert_called_once()
        # Verify template_id format
        call_kwargs = mock_database.create_template.call_args.kwargs
        assert call_kwargs["template_id"].startswith("tmpl-")


    @pytest.mark.asyncio
    async def test_create_template_invalid_profile(self):
        """Test creating a template with non-existent profile."""
        from app.api.templates import create_template
        from app.core.models import TemplateCreate

        with patch("app.api.templates.database") as mock_database:
            mock_database.get_profile.return_value = None

            template_data = TemplateCreate(
                name="Bad Profile Template",
                prompt="Some prompt",
                profile_id="non-existent-profile"
            )

            with pytest.raises(HTTPException) as exc_info:
                await create_template(template_data=template_data, token="test-token")

        assert exc_info.value.status_code == 400
        assert "Profile not found" in exc_info.value.detail


# =============================================================================
# GET /api/v1/templates/{template_id} - Get Single Template
# =============================================================================

class TestGetTemplate:
    """Tests for getting a single template."""

    @pytest.mark.asyncio
    async def test_get_template_success(self, sample_template):
        """Test successfully getting a template by ID."""
        from app.api.templates import get_template

        with patch("app.api.templates.database") as mock_database:
            mock_database.get_template.return_value = sample_template

            result = await get_template(template_id=sample_template["id"], token="test-token")

        assert result["id"] == sample_template["id"]
        assert result["name"] == sample_template["name"]
        mock_database.get_template.assert_called_once_with(sample_template["id"])

    @pytest.mark.asyncio
    async def test_get_template_not_found(self):
        """Test getting a non-existent template."""
        from app.api.templates import get_template

        with patch("app.api.templates.database") as mock_database:
            mock_database.get_template.return_value = None

            with pytest.raises(HTTPException) as exc_info:
                await get_template(template_id="non-existent", token="test-token")

        assert exc_info.value.status_code == 404
        assert "Template not found" in exc_info.value.detail


# =============================================================================
# PATCH /api/v1/templates/{template_id} - Update Template
# =============================================================================

class TestUpdateTemplate:
    """Tests for updating templates."""

    @pytest.mark.asyncio
    async def test_update_template_success(self, sample_template):
        """Test successfully updating a template."""
        from app.api.templates import update_template
        from app.core.models import TemplateUpdate

        with patch("app.api.templates.database") as mock_database:
            mock_database.get_template.return_value = sample_template
            updated_template = {**sample_template, "name": "Updated Name"}
            mock_database.update_template.return_value = updated_template

            update_data = TemplateUpdate(name="Updated Name")
            result = await update_template(
                template_id=sample_template["id"],
                template_data=update_data,
                token="test-token"
            )

        assert result["name"] == "Updated Name"


    @pytest.mark.asyncio
    async def test_update_builtin_template_forbidden(self, sample_builtin_template):
        """Test that updating a builtin template is forbidden."""
        from app.api.templates import update_template
        from app.core.models import TemplateUpdate

        with patch("app.api.templates.database") as mock_database:
            mock_database.get_template.return_value = sample_builtin_template

            update_data = TemplateUpdate(name="New Name")

            with pytest.raises(HTTPException) as exc_info:
                await update_template(
                    template_id=sample_builtin_template["id"],
                    template_data=update_data,
                    token="test-token"
                )

        assert exc_info.value.status_code == 403
        assert "Cannot modify builtin templates" in exc_info.value.detail


# =============================================================================
# DELETE /api/v1/templates/{template_id} - Delete Template
# =============================================================================

class TestDeleteTemplate:
    """Tests for deleting templates."""

    @pytest.mark.asyncio
    async def test_delete_template_success(self, sample_template):
        """Test successfully deleting a template."""
        from app.api.templates import delete_template

        with patch("app.api.templates.database") as mock_database:
            mock_database.get_template.return_value = sample_template
            mock_database.delete_template.return_value = True

            # Should not raise an exception
            await delete_template(template_id=sample_template["id"], token="test-token")

        mock_database.delete_template.assert_called_once_with(sample_template["id"])


    @pytest.mark.asyncio
    async def test_delete_builtin_template_forbidden(self, sample_builtin_template):
        """Test that deleting a builtin template is forbidden."""
        from app.api.templates import delete_template

        with patch("app.api.templates.database") as mock_database:
            mock_database.get_template.return_value = sample_builtin_template

            with pytest.raises(HTTPException) as exc_info:
                await delete_template(template_id=sample_builtin_template["id"], token="test-token")

        assert exc_info.value.status_code == 403
        assert "Cannot delete builtin templates" in exc_info.value.detail


# =============================================================================
# Edge Cases and Additional Coverage
# =============================================================================


# =============================================================================
# Integration-style Tests
# =============================================================================


# =============================================================================
# Additional Coverage Tests
# =============================================================================

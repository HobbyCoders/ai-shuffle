"""
Comprehensive tests for the preferences API endpoints.

Tests cover:
- Preference CRUD operations (get, set, delete)
- User identity resolution (API user vs admin)
- Authentication requirements
- Error handling and edge cases
- Different value types (strings, numbers, objects, arrays)
"""

import pytest
from unittest.mock import patch, MagicMock


@pytest.mark.asyncio
async def test_preference_identity_resolution_runs_off_loop(monkeypatch):
    import threading
    from app.api import preferences
    loop_thread = threading.get_ident()
    calls = []
    def identity(request):
        calls.append(threading.get_ident())
        assert calls[-1] != loop_thread
        return "admin", "owner"
    monkeypatch.setattr(preferences, "get_user_identity", identity)
    monkeypatch.setattr(preferences.database, "get_all_user_preferences", lambda *a: [])
    monkeypatch.setattr(preferences.database, "get_user_preference", lambda *a: None)
    monkeypatch.setattr(preferences.database, "delete_user_preference", lambda *a: True)
    monkeypatch.setattr(preferences.database, "set_user_preference",
                        lambda *a, **kw: {"key": "theme", "value": "dark"})
    body = preferences.PreferenceValue(key="theme", value="dark")
    await preferences.get_all_preferences(None)
    await preferences.get_preference(None, "theme")
    await preferences.set_preference(None, "theme", body)
    await preferences.set_preference_post(None, "theme", body)
    await preferences.delete_preference(None, "theme")
    assert len(calls) == 5


class TestPreferencesModuleImports:
    """Verify preferences module can be imported correctly."""


    def test_preferences_router_prefix(self):
        """Preferences router should have correct prefix."""
        from app.api.preferences import router
        assert router.prefix == "/api/v1/preferences"


# =============================================================================
# Fixtures
# =============================================================================

@pytest.fixture
def sample_preference():
    """Sample preference data."""
    return {
        "id": 1,
        "user_type": "api_user",
        "user_id": "test-api-user-id",
        "key": "openTabs",
        "value": ["session-1", "session-2"],
        "updated_at": "2024-01-01T00:00:00"
    }


@pytest.fixture
def mock_request():
    """Mock FastAPI Request object."""
    request = MagicMock()
    request.state = MagicMock()
    return request


# =============================================================================
# User Identity Tests
# =============================================================================

class TestGetUserIdentity:
    """The API uses the same verified principal as global preference sync."""

    @pytest.mark.parametrize("identity", [
        ("api_user", "api-user-123"),
        ("admin", "local-owner"),
        ("paired", "paired-device-123"),
        ("account", "https://hub.example#account-123"),
    ])
    def test_delegates_to_verified_principal(self, mock_request, identity):
        from app.api.preferences import get_user_identity

        with patch("app.api.preferences.request_preference_identity", return_value=identity) as resolve:
            assert get_user_identity(mock_request) == identity
        resolve.assert_called_once_with(mock_request)

    def test_missing_principal_does_not_fall_back_to_admin(self, mock_request):
        from app.api.preferences import get_user_identity

        with patch("app.api.preferences.request_preference_identity", side_effect=PermissionError("Authenticated identity required")):
            with pytest.raises(PermissionError):
                get_user_identity(mock_request)


# =============================================================================
# GET Preference Tests
# =============================================================================

class TestGetPreference:
    """Test get_preference endpoint function."""

    @pytest.mark.asyncio
    async def test_get_preference_success(self, mock_request, sample_preference):
        """Should return preference when it exists."""
        from app.api.preferences import get_preference

        with patch("app.api.preferences.database") as mock_database:
            with patch("app.api.preferences.request_preference_identity") as mock_identity:
                mock_identity.return_value = ("api_user", "test-api-user-id")
                mock_database.get_user_preference.return_value = {
                    "key": "openTabs",
                    "value": ["session-1", "session-2"],
                    "updated_at": "2024-01-01T00:00:00"
                }

                result = await get_preference(
                    request=mock_request,
                    key="openTabs",
                    token="test-token"
                )

        assert result is not None
        assert result.key == "openTabs"
        assert result.value == ["session-1", "session-2"]
        assert result.updated_at == "2024-01-01T00:00:00"
        mock_database.get_user_preference.assert_called_once_with(
            "api_user", "test-api-user-id", "openTabs"
        )

    @pytest.mark.asyncio
    async def test_get_preference_not_found(self, mock_request):
        """Should return None when preference does not exist."""
        from app.api.preferences import get_preference

        with patch("app.api.preferences.database") as mock_database:
            with patch("app.api.preferences.request_preference_identity") as mock_identity:
                mock_identity.return_value = ("api_user", "test-api-user-id")
                mock_database.get_user_preference.return_value = None

                result = await get_preference(
                    request=mock_request,
                    key="nonexistent",
                    token="test-token"
                )

        assert result is None


# =============================================================================
# PUT Preference Tests
# =============================================================================

class TestSetPreference:
    """Test set_preference endpoint function."""

    @pytest.mark.asyncio
    async def test_set_preference_success(self, mock_request):
        """Should set preference successfully."""
        from app.api.preferences import set_preference, PreferenceValue

        with patch("app.api.preferences.database") as mock_database:
            with patch("app.api.preferences.request_preference_identity") as mock_identity:
                mock_identity.return_value = ("api_user", "test-api-user-id")
                mock_database.set_user_preference.return_value = {
                    "key": "openTabs",
                    "value": ["session-1", "session-2", "session-3"],
                    "updated_at": "2024-01-02T00:00:00"
                }

                body = PreferenceValue(
                    key="openTabs",
                    value=["session-1", "session-2", "session-3"]
                )
                result = await set_preference(
                    request=mock_request,
                    key="openTabs",
                    body=body,
                    token="test-token"
                )

        assert result.key == "openTabs"
        assert result.value == ["session-1", "session-2", "session-3"]
        assert result.updated_at == "2024-01-02T00:00:00"
        mock_database.set_user_preference.assert_called_once_with(
            "api_user", "test-api-user-id", "openTabs",
            ["session-1", "session-2", "session-3"], only_if_missing=False
        )


    @pytest.mark.asyncio
    async def test_set_preference_admin_user(self, mock_request):
        """Should use admin identity for admin users."""
        from app.api.preferences import set_preference, PreferenceValue

        with patch("app.api.preferences.database") as mock_database:
            with patch("app.api.preferences.request_preference_identity") as mock_identity:
                mock_identity.return_value = ("admin", "superadmin")
                mock_database.set_user_preference.return_value = {
                    "key": "adminSetting",
                    "value": "secret",
                    "updated_at": "2024-01-02T00:00:00"
                }

                body = PreferenceValue(key="adminSetting", value="secret")
                await set_preference(
                    request=mock_request,
                    key="adminSetting",
                    body=body,
                    token="test-token"
                )

        mock_database.set_user_preference.assert_called_once_with(
            "admin", "superadmin", "adminSetting", "secret", only_if_missing=False
        )


# =============================================================================
# POST Preference Tests (for sendBeacon support)
# =============================================================================

class TestSetPreferencePost:
    """Test set_preference_post endpoint function.

    This endpoint mirrors PUT functionality but accepts POST requests.
    Needed for navigator.sendBeacon() which only supports POST method.
    """

    @pytest.mark.asyncio
    async def test_set_preference_post_success(self, mock_request):
        """Should set preference via POST successfully."""
        from app.api.preferences import set_preference_post, PreferenceValue

        with patch("app.api.preferences.database") as mock_database:
            with patch("app.api.preferences.request_preference_identity") as mock_identity:
                mock_identity.return_value = ("api_user", "test-api-user-id")
                mock_database.set_user_preference.return_value = {
                    "key": "theme_settings",
                    "value": {"preset": "dark", "customColors": []},
                    "updated_at": "2024-01-02T00:00:00"
                }

                body = PreferenceValue(
                    key="theme_settings",
                    value={"preset": "dark", "customColors": []}
                )
                result = await set_preference_post(
                    request=mock_request,
                    key="theme_settings",
                    body=body,
                    token="test-token"
                )

        assert result.key == "theme_settings"
        assert result.value == {"preset": "dark", "customColors": []}
        assert result.updated_at == "2024-01-02T00:00:00"
        mock_database.set_user_preference.assert_called_once_with(
            "api_user", "test-api-user-id", "theme_settings",
            {"preset": "dark", "customColors": []}, only_if_missing=False
        )


# =============================================================================
# DELETE Preference Tests
# =============================================================================

class TestDeletePreference:
    """Test delete_preference endpoint function."""

    @pytest.mark.asyncio
    async def test_delete_preference_success(self, mock_request):
        """Should delete preference successfully."""
        from app.api.preferences import delete_preference

        with patch("app.api.preferences.database") as mock_database:
            with patch("app.api.preferences.request_preference_identity") as mock_identity:
                mock_identity.return_value = ("api_user", "test-api-user-id")
                mock_database.delete_user_preference.return_value = True

                result = await delete_preference(
                    request=mock_request,
                    key="openTabs",
                    token="test-token"
                )

        assert result["deleted"] is True
        mock_database.delete_user_preference.assert_called_once_with(
            "api_user", "test-api-user-id", "openTabs"
        )


# =============================================================================
# Edge Cases and Value Types Tests
# =============================================================================


# =============================================================================
# User Isolation Tests
# =============================================================================

class TestUserIsolation:
    """Test that preferences are isolated between users."""

    @pytest.mark.asyncio
    async def test_different_api_users_get_different_preferences(self, mock_request):
        """Different API users should have separate preference namespaces."""
        from app.api.preferences import get_preference

        with patch("app.api.preferences.database") as mock_database:
            with patch("app.api.preferences.request_preference_identity") as mock_identity:
                # First user
                mock_identity.return_value = ("api_user", "user-1")
                mock_database.get_user_preference.return_value = {
                    "key": "theme",
                    "value": "dark"
                }

                await get_preference(
                    request=mock_request,
                    key="theme",
                    token="test-token"
                )

                # Verify called with first user's ID
                mock_database.get_user_preference.assert_called_with(
                    "api_user", "user-1", "theme"
                )

                # Second user
                mock_identity.return_value = ("api_user", "user-2")
                mock_database.get_user_preference.return_value = {
                    "key": "theme",
                    "value": "light"
                }

                await get_preference(
                    request=mock_request,
                    key="theme",
                    token="test-token"
                )

                # Verify called with second user's ID
                mock_database.get_user_preference.assert_called_with(
                    "api_user", "user-2", "theme"
                )


# =============================================================================
# PreferenceValue Model Validation Tests
# =============================================================================


# =============================================================================
# PreferenceResponse Model Tests
# =============================================================================

"""
Comprehensive tests for the profiles API endpoints.

Tests cover:
- Profile CRUD operations (list, get, create, update, delete)
- Profile agents management (list, create, update, delete)
- Enabled agents management (get, update, enable, disable)
- Profile export/import functionality
- Authentication requirements (auth vs admin)
- API user access restrictions
- Error handling and validation
"""

import pytest
from tests.builtin_fixtures import create_unchanged_builtin
from datetime import datetime, timezone
from unittest.mock import patch, MagicMock
from fastapi import Request, HTTPException


@pytest.mark.parametrize("retired_id", ["Explore", "Plan", "general-purpose", "frontend-designer"])
def test_stale_retired_selection_loads_without_offering_it(authenticated_client, retired_id):
    from app.core.builtin_subagents import seed_builtin_subagents
    from app.core.agent_provider_models import available_subagents, available_voice_subagents
    from app.db import database

    # Retire a real unchanged built-in, not an already-empty roster.
    create_unchanged_builtin(retired_id)
    database.create_profile("owner-helper", "Helper", None, {"model": "opus"})
    database.create_profile("saved-caller", "Saved caller", None, {
        "model": "opus", "agent_invoke_mode": "custom", "enabled_agents": [retired_id, "owner-helper"],
    })
    seed_builtin_subagents()
    caller = authenticated_client.get("/api/v1/agents/saved-caller")
    assert caller.status_code == 200
    assert caller.json()["config"]["enabled_agents"] == [retired_id, "owner-helper"]
    nested = authenticated_client.get("/api/v1/agents/saved-caller/agents")
    assert nested.status_code == 200
    assert [row["id"] for row in nested.json()] == ["owner-helper"]
    mentions = authenticated_client.get("/api/v1/agents/saved-caller/subagents/all")
    assert mentions.status_code == 200
    assert retired_id not in {row["id"] for row in mentions.json()}
    assert [target.id for target in available_subagents("saved-caller", None)] == ["owner-helper"]
    assert retired_id not in {target.id for target in available_voice_subagents()}


def test_voice_entry_is_checked_on_every_write(authenticated_client):
    from app.db import database

    def config(value):
        return {"provider_models": {"__voice__": value}}

    url = "/api/v1/agents"
    bad = authenticated_client.post(url, json={"name": "Quiet", "config": config("off")})
    assert bad.status_code == 422 and "prov:off" in bad.json()["detail"]
    made = authenticated_client.post(url, json={"name": "Quiet", "config": config("prov:off")})
    assert made.status_code in (200, 201), made.text
    assert made.json()["config"]["provider_models"] == {"__voice__": "prov:off"}
    assert authenticated_client.put(f"{url}/quiet", json={"config": config("off")}).status_code == 422
    assert authenticated_client.post(f"{url}/import", json={
        "version": "1.0", "type": "ai-shuffle-agent",
        "agent": {"name": "In", **config("off")},
    }).status_code == 422
    # An odd value saved before this check neither breaks reads nor blocks other edits.
    database.create_profile("odd", "Odd", None, config("gpt-old"))
    assert authenticated_client.get(f"{url}/odd").status_code == 200
    kept = authenticated_client.put(f"{url}/odd", json={"name": "Renamed", "config": config("gpt-old")})
    assert kept.status_code == 200, kept.text


def test_a_rename_keeps_an_odd_voice_value_saved_with_spaces(authenticated_client):
    """The body is what the editor sends for a rename: it trims the saved value.

    Its side is ProfileCard.test.ts, "trims an old voice value when only the name changes".
    """
    from app.db import database

    database.create_profile("padded", "Padded", None, {"provider_models": {"__voice__": " gpt-old "}})
    body = {"name": "Renamed", "description": "Original description", "config": {
        "include_partial_messages": True, "provider_models": {"__voice__": "gpt-old"},
        "tool_selection_mode": "all", "enabled_agents": [], "agent_invoke_mode": "all",
        "system_prompt": {"type": "custom", "content": ""}}}
    kept = authenticated_client.put("/api/v1/agents/padded", json=body)
    assert kept.status_code == 200, kept.text
    # A new odd value is still refused.
    body["config"]["provider_models"]["__voice__"] = "gpt-older"
    assert authenticated_client.put("/api/v1/agents/padded", json=body).status_code == 422


# =============================================================================
# Helper to create mock request
# =============================================================================

def create_mock_request(api_user=None):
    """Create a mock FastAPI Request object."""
    mock_request = MagicMock(spec=Request)
    mock_request.state = MagicMock()
    mock_request.state.api_user = api_user
    return mock_request


# =============================================================================
# Sample Data
# =============================================================================

def sample_profile():
    """Create a sample profile for testing."""
    now = datetime.now(timezone.utc).isoformat()
    return {
        "id": "test-profile",
        "name": "Test Profile",
        "description": "A test profile",
        "config": {
            "model": "sonnet",
            "enabled_agents": ["agent-1", "agent-2"]
        },
        "is_builtin": False,
        "created_at": now,
        "updated_at": now
    }


def sample_subagent():
    """Create a sample subagent for testing."""
    now = datetime.now(timezone.utc).isoformat()
    return {
        "id": "test-subagent",
        "name": "Test Subagent",
        "description": "A test subagent",
        "prompt": "You are a test subagent",
        "tools": ["Bash", "Read"],
        "model": "sonnet",
        "is_builtin": False,
        "created_at": now,
        "updated_at": now
    }


# =============================================================================
# List Profiles Tests
# =============================================================================

class TestListProfilesEndpoint:
    """Test GET /api/v1/agents endpoint."""

    @pytest.mark.asyncio
    async def test_list_profiles_success(self):
        """Listing profiles should return all profiles."""
        from app.api.agents import list_profiles

        mock_request = create_mock_request()
        profile = sample_profile()

        with patch("app.api.agents.database") as mock_db:
            with patch("app.api.agents.get_api_user_from_request") as mock_api_user:
                mock_api_user.return_value = None  # Admin user
                mock_db.get_all_profiles.return_value = [profile]

                result = await list_profiles(mock_request, token="test-token")

                assert len(result) == 1
                assert result[0]["id"] == "test-profile"
                mock_db.get_all_profiles.assert_called_once()


    @pytest.mark.asyncio
    async def test_list_profiles_api_user_restricted(self):
        """API user with profile_ids should only see allowed profiles."""
        from app.api.agents import list_profiles

        mock_request = create_mock_request()
        profile = sample_profile()

        with patch("app.api.agents.database") as mock_db:
            with patch("app.api.agents.get_api_user_from_request") as mock_api_user:
                mock_api_user.return_value = {
                    "id": "api-user-1",
                    "profile_ids": ["test-profile", "other-profile"]
                }
                mock_db.get_profile.side_effect = lambda pid: profile if pid == "test-profile" else None

                result = await list_profiles(mock_request, token="test-token")

                # Only test-profile exists, other-profile returns None
                assert len(result) == 1
                assert result[0]["id"] == "test-profile"


# =============================================================================
# Get Profile Tests
# =============================================================================

class TestGetProfileEndpoint:
    """Test GET /api/v1/agents/{profile_id} endpoint."""

    @pytest.mark.asyncio
    async def test_get_profile_success(self):
        """Getting a profile should return profile details."""
        from app.api.agents import get_profile

        mock_request = create_mock_request()
        profile = sample_profile()

        with patch("app.api.agents.database") as mock_db:
            with patch("app.api.agents.get_api_user_from_request") as mock_api_user:
                mock_api_user.return_value = None
                mock_db.get_profile.return_value = profile

                result = await get_profile(mock_request, "test-profile", token="test-token")

                assert result["id"] == "test-profile"
                assert result["name"] == "Test Profile"


    @pytest.mark.asyncio
    async def test_get_profile_api_user_forbidden(self):
        """API user should not access profiles not in their list."""
        from app.api.agents import get_profile

        mock_request = create_mock_request()
        profile = sample_profile()

        with patch("app.api.agents.database") as mock_db:
            with patch("app.api.agents.get_api_user_from_request") as mock_api_user:
                mock_api_user.return_value = {
                    "id": "api-user-1",
                    "profile_ids": ["other-profile"]  # Does not include test-profile
                }
                mock_db.get_profile.return_value = profile

                with pytest.raises(HTTPException) as exc_info:
                    await get_profile(mock_request, "test-profile", token="test-token")

                assert exc_info.value.status_code == 403
                assert "access denied" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_get_profile_api_user_allowed(self):
        """API user should access profiles in their list."""
        from app.api.agents import get_profile

        mock_request = create_mock_request()
        profile = sample_profile()

        with patch("app.api.agents.database") as mock_db:
            with patch("app.api.agents.get_api_user_from_request") as mock_api_user:
                mock_api_user.return_value = {
                    "id": "api-user-1",
                    "profile_ids": ["test-profile"]
                }
                mock_db.get_profile.return_value = profile

                result = await get_profile(mock_request, "test-profile", token="test-token")

                assert result["id"] == "test-profile"


# =============================================================================
# Create Profile Tests
# =============================================================================

class TestCreateProfileEndpoint:
    """Test POST /api/v1/agents endpoint."""

    @pytest.mark.asyncio
    async def test_create_profile_success(self):
        """Creating a profile should return the new profile."""
        from app.api.agents import create_profile
        from app.core.models import ProfileCreate, ProfileConfig

        now = datetime.now(timezone.utc).isoformat()
        created_profile = {
            "id": "new-profile",
            "name": "New Profile",
            "description": "A new profile",
            "config": {"model": "sonnet"},
            "is_builtin": False,
            "created_at": now,
            "updated_at": now
        }

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = None  # Doesn't exist
            mock_db.create_profile.return_value = created_profile

            request = ProfileCreate(
                id="new-profile",
                name="New Profile",
                description="A new profile",
                config=ProfileConfig(model="sonnet")
            )

            result = await create_profile(request, token="test-token")

            assert result["id"] == "new-profile"
            assert result["name"] == "New Profile"
            mock_db.create_profile.assert_called_once()

    @pytest.mark.asyncio
    async def test_create_profile_conflict_auto_uniquifies(self):
        """A taken ID is auto-uniquified with a numeric suffix (see PR #109).

        The endpoint no longer raises 409 on a plain conflict — it appends
        ``-1``, ``-2``, ... until a free id is found, then persists that.
        """
        from app.api.agents import create_profile
        from app.core.models import ProfileCreate, ProfileConfig

        existing = sample_profile()  # id == "test-profile"
        created = {**existing, "id": "test-profile-1"}

        with patch("app.api.agents.database") as mock_db:
            # "test-profile" is taken; the suffixed id is free, so the loop
            # terminates after exactly one bump.
            mock_db.get_profile.side_effect = (
                lambda pid: existing if pid == "test-profile" else None
            )
            mock_db.create_profile.return_value = created

            request = ProfileCreate(
                id="test-profile",
                name="Duplicate Profile",
                config=ProfileConfig(model="sonnet"),
            )

            result = await create_profile(request, token="test-token")

            assert result["id"] == "test-profile-1"
            assert mock_db.create_profile.call_args.kwargs["profile_id"] == "test-profile-1"

    @pytest.mark.asyncio
    async def test_create_profile_unique_id_search_is_bounded(self):
        """A store that always reports a conflict must not loop unbounded.

        Regression guard for the OOM where ``get_profile`` returning truthy for
        every id span the uniqueness loop forever — each call accreted onto the
        MagicMock call history until RAM hit tens of GB. The loop is now capped
        and raises 409 instead of spinning.
        """
        from app.api.agents import create_profile
        from app.core.models import ProfileCreate, ProfileConfig

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = sample_profile()  # always "exists"

            request = ProfileCreate(
                id="test-profile",
                name="Duplicate Profile",
                config=ProfileConfig(model="sonnet"),
            )

            with pytest.raises(HTTPException) as exc_info:
                await create_profile(request, token="test-token")

            assert exc_info.value.status_code == 409
            # Bounded: the DB was consulted a finite number of times, not forever.
            assert mock_db.get_profile.call_count <= 10002
            # And nothing was actually created.
            mock_db.create_profile.assert_not_called()


# =============================================================================
# Update Profile Tests
# =============================================================================

class TestUpdateProfileEndpoint:
    """Test PUT /api/v1/agents/{profile_id} endpoint."""

    @pytest.mark.asyncio
    async def test_update_profile_success(self):
        """Updating a profile should return updated profile."""
        from app.api.agents import update_profile
        from app.core.models import ProfileUpdate

        profile = sample_profile()
        updated_profile = {**profile, "name": "Updated Name"}

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile
            mock_db.update_profile.return_value = updated_profile

            request = ProfileUpdate(name="Updated Name")
            result = await update_profile("test-profile", request, token="test-token")

            assert result["name"] == "Updated Name"


    @pytest.mark.asyncio
    async def test_update_config_is_full_replacement(self):
        """PUT ``config`` replaces the stored config; it is not merged.

        The agent editor (ProfileCard.svelte buildProfilePayload) always sends
        the complete config and relies on replacement to clear fields, e.g.
        switching tool access to 'all' drops ``allowed_tools`` by omitting it.
        """
        from app.api.agents import update_profile
        from app.core.models import ProfileUpdate, ProfileConfig

        profile = {**sample_profile(), "config": {"model": "sonnet", "allowed_tools": ["Read"]}}
        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile
            mock_db.update_profile.return_value = profile
            await update_profile(
                "test-profile", ProfileUpdate(config=ProfileConfig(model="opus")), token="t"
            )
        written = mock_db.update_profile.call_args.kwargs["config"]
        assert written.get("model") == "opus"
        assert "allowed_tools" not in written


# =============================================================================
# Retired cross-provider subagent leg (ruling D4, 2026-08-12)
# =============================================================================

class TestRetiredSubagentLegKeys:
    """The cross-provider subagent leg was removed with the translator gateway.

    ``subagent_provider``/``subagent_model`` are no longer ProfileConfig fields
    and there is no validator for them any more. Old stored agent rows still
    carry the keys, and a full-config PUT round-trips them back at us — those
    saves MUST succeed (they used to 400) and the keys must simply be dropped by
    Pydantic rather than persisted.
    """


    @pytest.mark.asyncio
    async def test_legacy_subagent_leg_keys_are_ignored_on_update(self):
        """PUT of an old row's full config succeeds; the keys are not saved."""
        from app.api.agents import update_profile
        from app.core.models import ProfileUpdate

        profile = sample_profile()
        updated = {**profile, "config": {"model": "op/main", "provider": "op"}}
        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile
            mock_db.update_profile.return_value = updated

            request = ProfileUpdate.model_validate({
                "config": {
                    "model": "op/main", "provider": "op", "max_turns": 10,
                    "subagent_provider": "sub", "subagent_model": "sub/model",
                },
            })
            result = await update_profile("test-profile", request, token="test-token")

            assert result["config"]["model"] == "op/main"
            mock_db.update_profile.assert_called_once()
            mock_db.get_model_provider.assert_not_called()
            saved = mock_db.update_profile.call_args.kwargs["config"]
            assert saved["provider"] == "op"
            assert saved["max_turns"] == 10
            assert "subagent_provider" not in saved
            assert "subagent_model" not in saved


# =============================================================================
# Delete Profile Tests
# =============================================================================

class TestDeleteProfileEndpoint:
    """Test DELETE /api/v1/agents/{profile_id} endpoint."""

    @pytest.mark.asyncio
    async def test_delete_profile_success(self):
        """Deleting a profile should return None (204)."""
        from app.api.agents import delete_profile

        profile = sample_profile()

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile
            mock_db.get_automations_for_profile.return_value = []
            mock_db.delete_profile.return_value = True

            result = await delete_profile("test-profile", token="test-token")

            assert result is None
            mock_db.delete_profile.assert_called_once_with("test-profile")

    @pytest.mark.asyncio
    async def test_delete_profile_blocked_by_automations(self):
        """An agent still referenced by an automation must 409, not blow up on the FK."""
        from app.api.agents import delete_profile

        profile = sample_profile()

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile
            mock_db.get_automations_for_profile.return_value = [
                {"id": "auto-1", "name": "Nightly sync"}
            ]

            with pytest.raises(HTTPException) as exc_info:
                await delete_profile("test-profile", token="test-token")

            assert exc_info.value.status_code == 409
            assert "Nightly sync" in exc_info.value.detail
            mock_db.delete_profile.assert_not_called()


# =============================================================================
# Get Profile Agents Tests
# =============================================================================

class TestGetProfileAgentsEndpoint:
    """Test GET /api/v1/agents/{profile_id}/agents endpoint."""

    @pytest.mark.asyncio
    async def test_get_profile_agents_success(self):
        """Getting profile agents should return full subagent data."""
        from app.api.agents import get_profile_agents

        mock_request = create_mock_request()
        profile = sample_profile()
        subagent = sample_subagent()

        with patch("app.api.agents.database") as mock_db:
            with patch("app.api.agents.get_api_user_from_request") as mock_api_user:
                mock_api_user.return_value = None
                mock_db.get_profile.return_value = profile
                mock_db.get_subagent.side_effect = lambda aid: subagent if aid == "agent-1" else None

                result = await get_profile_agents(mock_request, "test-profile", token="test-token")

                # Only agent-1 was found
                assert len(result) == 1
                assert result[0].id == "test-subagent"


    @pytest.mark.asyncio
    async def test_get_profile_agents_api_user_restricted(self):
        """API user with profile_id restriction should be denied."""
        from app.api.agents import get_profile_agents

        mock_request = create_mock_request()
        profile = sample_profile()

        with patch("app.api.agents.database") as mock_db:
            with patch("app.api.agents.get_api_user_from_request") as mock_api_user:
                mock_api_user.return_value = {
                    "id": "api-user-1",
                    "profile_ids": ["other-profile"]  # Different profile
                }
                mock_db.get_profile.return_value = profile

                with pytest.raises(HTTPException) as exc_info:
                    await get_profile_agents(mock_request, "test-profile", token="test-token")

                assert exc_info.value.status_code == 403


# =============================================================================
# Create Profile Agent Tests
# =============================================================================

class TestCreateProfileAgentEndpoint:
    """Test POST /api/v1/agents/{profile_id}/agents endpoint."""

    @pytest.mark.asyncio
    async def test_create_profile_agent_success(self):
        """Creating a profile agent should return the new subagent."""
        from app.api.agents import create_profile_agent, ProfileSubagentRequest

        profile = sample_profile()
        now = datetime.now(timezone.utc).isoformat()
        created_subagent = {
            "id": "new-agent",
            "name": "New Agent",
            "description": "A new agent",
            "prompt": "You are a new agent",
            "tools": None,
            "model": None,
            "is_builtin": False,
            "created_at": now,
            "updated_at": now
        }

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile
            mock_db.get_subagent.return_value = None  # Doesn't exist yet
            mock_db.create_subagent.return_value = created_subagent
            mock_db.update_profile.return_value = profile

            request = ProfileSubagentRequest(
                name="New Agent",
                description="A new agent",
                prompt="You are a new agent"
            )

            result = await create_profile_agent("test-profile", request, token="test-token")

            assert result.name == "New Agent"


    @pytest.mark.asyncio
    async def test_create_profile_agent_conflict(self):
        """Creating a profile agent with existing ID should fail."""
        from app.api.agents import create_profile_agent, ProfileSubagentRequest

        profile = sample_profile()
        subagent = sample_subagent()

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile
            mock_db.get_subagent.return_value = subagent  # Already exists

            request = ProfileSubagentRequest(
                name="Test Subagent",  # Will generate id "test-subagent"
                description="A new agent",
                prompt="You are a new agent"
            )

            with pytest.raises(HTTPException) as exc_info:
                await create_profile_agent("test-profile", request, token="test-token")

            assert exc_info.value.status_code == 409
            assert "already exists" in exc_info.value.detail.lower()


# =============================================================================
# Update Profile Agent Tests
# =============================================================================

class TestUpdateProfileAgentEndpoint:
    """Test PUT /api/v1/agents/{profile_id}/agents/{agent_name} endpoint."""


    @pytest.mark.asyncio
    async def test_update_profile_agent_by_name(self):
        """Updating a profile agent by name should work."""
        from app.api.agents import update_profile_agent, ProfileSubagentRequest

        profile_with_agent = {
            "id": "test-profile",
            "name": "Test Profile",
            "config": {"enabled_agents": ["test-subagent"]},
            "is_builtin": False,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat()
        }
        subagent = sample_subagent()
        updated_subagent = {**subagent, "description": "Updated description"}

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile_with_agent
            # First call (by name) returns None, second call (by ID from enabled_agents) returns subagent
            mock_db.get_subagent.side_effect = lambda aid: subagent if aid == "test-subagent" else None
            mock_db.update_subagent.return_value = updated_subagent

            request = ProfileSubagentRequest(
                description="Updated description",
                prompt="Updated prompt"
            )

            result = await update_profile_agent("test-profile", "Test Subagent", request, token="test-token")

            assert result.description == "Updated description"


# =============================================================================
# Delete Profile Agent Tests
# =============================================================================

class TestDeleteProfileAgentEndpoint:
    """Test DELETE /api/v1/agents/{profile_id}/agents/{agent_name} endpoint."""

    @pytest.mark.asyncio
    async def test_delete_profile_agent_success(self):
        """Deleting a profile agent should return None (204)."""
        from app.api.agents import delete_profile_agent

        profile_with_agent = {
            "id": "test-profile",
            "name": "Test Profile",
            "config": {"enabled_agents": ["test-subagent"]},
            "is_builtin": False,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat()
        }
        subagent = sample_subagent()

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile_with_agent
            mock_db.get_subagent.return_value = subagent
            mock_db.update_profile.return_value = profile_with_agent
            mock_db.delete_subagent.return_value = True
            mock_db.get_automations_for_profile.return_value = []

            result = await delete_profile_agent("test-profile", "test-subagent", token="test-token")

            assert result is None
            mock_db.delete_subagent.assert_called_once_with("test-subagent")

    @pytest.mark.asyncio
    async def test_delete_profile_agent_removes_from_enabled(self):
        """Deleting a profile agent should remove it from enabled_agents."""
        from app.api.agents import delete_profile_agent

        profile_with_agent = {
            "id": "test-profile",
            "name": "Test Profile",
            "config": {"enabled_agents": ["test-subagent", "other-agent"]},
            "is_builtin": False,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat()
        }
        subagent = sample_subagent()

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile_with_agent
            mock_db.get_subagent.return_value = subagent
            mock_db.update_profile.return_value = profile_with_agent
            mock_db.delete_subagent.return_value = True
            mock_db.get_automations_for_profile.return_value = []

            await delete_profile_agent("test-profile", "test-subagent", token="test-token")

            # Verify update_profile was called with agent removed
            call_kwargs = mock_db.update_profile.call_args[1]
            assert "test-subagent" not in call_kwargs["config"]["enabled_agents"]

    @pytest.mark.asyncio
    async def test_delete_profile_agent_blocked_by_automation(self):
        """Subagent referenced by automations should raise 409 and leave everything untouched."""
        from app.api.agents import delete_profile_agent

        profile_with_agent = {
            "id": "test-profile",
            "name": "Test Profile",
            "config": {"enabled_agents": ["test-subagent"]},
            "is_builtin": False,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat()
        }
        subagent = sample_subagent()

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile_with_agent
            mock_db.get_subagent.return_value = subagent
            mock_db.get_automations_for_profile.return_value = [
                {"name": "Nightly Sync"}, {"name": "Weekly Report"}
            ]

            with pytest.raises(HTTPException) as exc_info:
                await delete_profile_agent("test-profile", "test-subagent", token="test-token")

            assert exc_info.value.status_code == 409
            assert "2 automation(s)" in exc_info.value.detail
            assert "Nightly Sync" in exc_info.value.detail
            assert "Weekly Report" in exc_info.value.detail
            mock_db.update_profile.assert_not_called()
            mock_db.delete_subagent.assert_not_called()


# =============================================================================
# Get Enabled Agents Tests
# =============================================================================

class TestGetEnabledAgentsEndpoint:
    """Test GET /api/v1/agents/{profile_id}/enabled-agents endpoint."""

    @pytest.mark.asyncio
    async def test_get_enabled_agents_success(self):
        """Getting enabled agents should return list of IDs."""
        from app.api.agents import get_enabled_agents

        mock_request = create_mock_request()
        profile = sample_profile()

        with patch("app.api.agents.database") as mock_db:
            with patch("app.api.agents.get_api_user_from_request") as mock_api_user:
                mock_api_user.return_value = None
                mock_db.get_profile.return_value = profile

                result = await get_enabled_agents(mock_request, "test-profile", token="test-token")

                assert result == ["agent-1", "agent-2"]


    @pytest.mark.asyncio
    async def test_get_enabled_agents_api_user_restricted(self):
        """API user with profile_id restriction should be denied."""
        from app.api.agents import get_enabled_agents

        mock_request = create_mock_request()
        profile = sample_profile()

        with patch("app.api.agents.database") as mock_db:
            with patch("app.api.agents.get_api_user_from_request") as mock_api_user:
                mock_api_user.return_value = {
                    "id": "api-user-1",
                    "profile_ids": ["other-profile"]
                }
                mock_db.get_profile.return_value = profile

                with pytest.raises(HTTPException) as exc_info:
                    await get_enabled_agents(mock_request, "test-profile", token="test-token")

                assert exc_info.value.status_code == 403


# =============================================================================
# Update Enabled Agents Tests
# =============================================================================

class TestUpdateEnabledAgentsEndpoint:
    """Test PUT /api/v1/agents/{profile_id}/enabled-agents endpoint."""

    @pytest.mark.asyncio
    async def test_update_enabled_agents_success(self):
        """Updating enabled agents should work."""
        from app.api.agents import update_enabled_agents, EnabledAgentsRequest

        profile = sample_profile()
        subagents = [
            {"id": "agent-3", "name": "Agent 3"},
            {"id": "agent-4", "name": "Agent 4"}
        ]

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile
            mock_db.get_all_subagents.return_value = subagents
            mock_db.update_profile.return_value = profile

            request = EnabledAgentsRequest(enabled_agents=["agent-3", "agent-4"])
            result = await update_enabled_agents("test-profile", request, token="test-token")

            assert result == ["agent-3", "agent-4"]

    @pytest.mark.asyncio
    async def test_update_enabled_agents_invalid_ids(self):
        """Updating with invalid agent IDs should fail."""
        from app.api.agents import update_enabled_agents, EnabledAgentsRequest

        profile = sample_profile()

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile
            mock_db.get_all_subagents.return_value = [{"id": "valid-agent"}]

            request = EnabledAgentsRequest(enabled_agents=["valid-agent", "invalid-agent"])

            with pytest.raises(HTTPException) as exc_info:
                await update_enabled_agents("test-profile", request, token="test-token")

            assert exc_info.value.status_code == 400
            assert "invalid-agent" in exc_info.value.detail


# =============================================================================
# Enable Subagent Tests
# =============================================================================

class TestEnableSubagentEndpoint:
    """Test POST /api/v1/agents/{profile_id}/enabled-agents/{subagent_id} endpoint."""

    @pytest.mark.asyncio
    async def test_enable_subagent_success(self):
        """Enabling a subagent should return success."""
        from app.api.agents import enable_subagent

        profile = sample_profile()
        subagent = sample_subagent()

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile
            mock_db.get_subagent.return_value = subagent
            mock_db.update_profile.return_value = profile

            result = await enable_subagent("test-profile", "test-subagent", token="test-token")

            assert result["enabled"] is True
            assert result["subagent_id"] == "test-subagent"

    @pytest.mark.asyncio
    async def test_enable_subagent_already_enabled(self):
        """Enabling an already enabled subagent should succeed without update."""
        from app.api.agents import enable_subagent

        profile = {
            "id": "test-profile",
            "name": "Test Profile",
            "config": {"enabled_agents": ["test-subagent"]},  # Already enabled
            "is_builtin": False,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat()
        }
        subagent = sample_subagent()

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile
            mock_db.get_subagent.return_value = subagent

            result = await enable_subagent("test-profile", "test-subagent", token="test-token")

            assert result["enabled"] is True
            # update_profile should not be called if already enabled
            mock_db.update_profile.assert_not_called()


# =============================================================================
# Disable Subagent Tests
# =============================================================================

class TestDisableSubagentEndpoint:
    """Test DELETE /api/v1/agents/{profile_id}/enabled-agents/{subagent_id} endpoint."""

    @pytest.mark.asyncio
    async def test_disable_subagent_success(self):
        """Disabling a subagent should return success."""
        from app.api.agents import disable_subagent

        profile = {
            "id": "test-profile",
            "name": "Test Profile",
            "config": {"enabled_agents": ["test-subagent", "other-agent"]},
            "is_builtin": False,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat()
        }

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile
            mock_db.update_profile.return_value = profile

            result = await disable_subagent("test-profile", "test-subagent", token="test-token")

            assert result["enabled"] is False
            assert result["subagent_id"] == "test-subagent"


# =============================================================================
# Export Profile Tests
# =============================================================================

class TestExportProfileEndpoint:
    """Test GET /api/v1/agents/{profile_id}/export endpoint."""

    @pytest.mark.asyncio
    async def test_export_profile_success(self):
        """Exporting a profile should return agent export data."""
        from app.api.agents import export_profile

        mock_request = create_mock_request()
        profile = sample_profile()

        with patch("app.api.agents.database") as mock_db:
            with patch("app.api.agents.get_api_user_from_request") as mock_api_user:
                mock_api_user.return_value = None
                mock_db.get_profile.return_value = profile

                result = await export_profile(mock_request, "test-profile", token="test-token")

                # Result is a JSONResponse, check the body
                import json
                body = json.loads(result.body)
                assert body["version"] == "1.0"
                assert body["type"] == "ai-shuffle-agent"
                assert body["agent"]["name"] == "Test Profile"

    @pytest.mark.asyncio
    async def test_export_profile_with_system_prompt(self):
        """Exporting a profile with system prompt should include it."""
        from app.api.agents import export_profile

        mock_request = create_mock_request()
        profile = {
            "id": "custom-profile",
            "name": "Custom Profile",
            "description": "A custom profile",
            "config": {
                "model": "opus",
                "system_prompt": {
                    "type": "custom",
                    "content": "You are a custom assistant",
                    "inject_env_details": True
                },
                "allowed_tools": ["Bash", "Read"],
                "enabled_agents": ["agent-1"],
                "provider_models": {
                    "__native__": "opus",
                    "provider-1": "gpt-5",
                },
            },
            "is_builtin": False,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat()
        }

        with patch("app.api.agents.database") as mock_db:
            with patch("app.api.agents.get_api_user_from_request") as mock_api_user:
                mock_api_user.return_value = None
                mock_db.get_profile.return_value = profile

                result = await export_profile(mock_request, "custom-profile", token="test-token")

                import json
                body = json.loads(result.body)
                assert body["agent"]["system_prompt_content"] == "You are a custom assistant"
                assert body["agent"]["allowed_tools"] == ["Bash", "Read"]
                assert body["agent"]["provider_models"] == {
                    "__native__": "opus",
                    "provider-1": "gpt-5",
                }
                # SDK-era fields are no longer part of the export wire shape
                assert "system_prompt_type" not in body["agent"]
                assert "thinking_mode" not in body["agent"]
                # A stored row still carrying the retired environment switch
                # exports without it, under either name.
                assert "inject_env" not in result.body.decode()
                # setting_sources IS exported again (fluid honors it); null
                # when the profile never set one.
                assert body["agent"]["setting_sources"] is None


    @pytest.mark.asyncio
    async def test_export_profile_api_user_restricted(self):
        """API user with profile_id restriction should be denied."""
        from app.api.agents import export_profile

        mock_request = create_mock_request()
        profile = sample_profile()

        with patch("app.api.agents.database") as mock_db:
            with patch("app.api.agents.get_api_user_from_request") as mock_api_user:
                mock_api_user.return_value = {
                    "id": "api-user-1",
                    "profile_ids": ["other-profile"]
                }
                mock_db.get_profile.return_value = profile

                with pytest.raises(HTTPException) as exc_info:
                    await export_profile(mock_request, "test-profile", token="test-token")

                assert exc_info.value.status_code == 403


# =============================================================================
# Import Profile Tests
# =============================================================================

class TestImportProfileEndpoint:
    """Test POST /api/v1/agents/import endpoint."""

    @pytest.mark.asyncio
    async def test_import_profile_success(self):
        """Importing a profile should return the new profile."""
        from app.api.agents import import_profile
        from app.core.models import AgentImportRequest, AgentImportData

        now = datetime.now(timezone.utc).isoformat()
        created_profile = {
            "id": "imported-agent",
            "name": "Imported Agent",
            "description": "An imported agent",
            "config": {"model": "sonnet"},
            "is_builtin": False,
            "created_at": now,
            "updated_at": now
        }

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = None  # ID doesn't exist
            mock_db.create_profile.return_value = created_profile

            request = AgentImportRequest(
                version="1.0",
                type="ai-shuffle-agent",
                agent=AgentImportData(
                    name="Imported Agent",
                    description="An imported agent",
                    model="sonnet"
                )
            )

            result = await import_profile(request, token="test-token")

            assert result["name"] == "Imported Agent"


    @pytest.mark.asyncio
    async def test_import_profile_id_increment(self):
        """Importing with conflicting ID should increment."""
        from app.api.agents import import_profile
        from app.core.models import AgentImportRequest, AgentImportData

        now = datetime.now(timezone.utc).isoformat()
        created_profile = {
            "id": "imported-agent-1",
            "name": "Imported Agent",
            "description": None,
            "config": {"model": "sonnet"},
            "is_builtin": False,
            "created_at": now,
            "updated_at": now
        }

        call_count = [0]

        def mock_get_profile(profile_id):
            call_count[0] += 1
            if call_count[0] == 1:
                return {"id": "imported-agent"}  # First call returns existing
            return None  # Second call returns None

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.side_effect = mock_get_profile
            mock_db.create_profile.return_value = created_profile

            request = AgentImportRequest(
                version="1.0",
                type="ai-shuffle-agent",
                agent=AgentImportData(name="Imported Agent")
            )

            await import_profile(request, token="test-token")

            # Verify the profile was created with incremented ID
            call_kwargs = mock_db.create_profile.call_args[1]
            assert call_kwargs["profile_id"] == "imported-agent-1"


    @pytest.mark.asyncio
    async def test_import_profile_unsupported_version(self):
        """Importing with unsupported version should fail."""
        from app.api.agents import import_profile
        from app.core.models import AgentImportRequest, AgentImportData

        request = AgentImportRequest(
            version="99.0",
            type="ai-shuffle-agent",
            agent=AgentImportData(name="Imported Agent")
        )

        with pytest.raises(HTTPException) as exc_info:
            await import_profile(request, token="test-token")

        assert exc_info.value.status_code == 400
        assert "unsupported export version" in exc_info.value.detail.lower()

    @pytest.mark.asyncio

    @pytest.mark.asyncio
    async def test_import_profile_with_custom_system_prompt(self):
        """Importing with custom system prompt should work."""
        from app.api.agents import import_profile
        from app.core.models import AgentImportRequest, AgentImportData

        now = datetime.now(timezone.utc).isoformat()
        created_profile = {
            "id": "custom-prompt-agent",
            "name": "Custom Prompt Agent",
            "description": None,
            "config": {"model": "sonnet"},
            "is_builtin": False,
            "created_at": now,
            "updated_at": now
        }

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = None
            mock_db.create_profile.return_value = created_profile

            # An older export file, parsed the way the route parses it. It
            # still carries the retired environment switch.
            request = AgentImportRequest.model_validate({
                "version": "1.0",
                "type": "ai-shuffle-agent",
                "agent": {
                    "name": "Custom Prompt Agent",
                    "system_prompt_type": "custom",
                    "system_prompt_content": "You are a custom agent",
                    "system_prompt_inject_env": True,
                },
            })
            assert "system_prompt_inject_env" not in AgentImportData.model_fields

            await import_profile(request, token="test-token")

            call_kwargs = mock_db.create_profile.call_args[1]
            config = call_kwargs["config"]
            assert config["system_prompt"] == {
                "type": "custom", "content": "You are a custom agent",
            }


# =============================================================================
# Edge Cases and Error Handling
# =============================================================================

class TestEdgeCases:
    """Test edge cases and error handling."""


    @pytest.mark.asyncio
    async def test_create_agent_id_generation(self):
        """Agent ID should be properly generated from name."""
        from app.api.agents import create_profile_agent, ProfileSubagentRequest

        profile = sample_profile()
        now = datetime.now(timezone.utc).isoformat()
        created_subagent = {
            "id": "my-new-agent",
            "name": "My_New Agent",
            "description": "Description",
            "prompt": "Prompt",
            "tools": None,
            "model": None,
            "is_builtin": False,
            "created_at": now,
            "updated_at": now
        }

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile
            mock_db.get_subagent.return_value = None
            mock_db.create_subagent.return_value = created_subagent
            mock_db.update_profile.return_value = profile

            request = ProfileSubagentRequest(
                name="My_New Agent",  # Underscores and spaces
                description="Description",
                prompt="Prompt"
            )

            await create_profile_agent("test-profile", request, token="test-token")

            # Verify create_subagent was called with properly transformed ID
            call_kwargs = mock_db.create_subagent.call_args[1]
            assert call_kwargs["subagent_id"] == "my-new-agent"


    @pytest.mark.asyncio
    @pytest.mark.parametrize("effort", ["xhigh", "ultra"])
    async def test_import_profile_with_all_optional_fields(self, effort):
        """Importing with all optional fields should populate config correctly."""
        from app.api.agents import import_profile
        from app.core.models import AgentImportRequest, AgentImportData, AIToolsConfig

        now = datetime.now(timezone.utc).isoformat()
        created_profile = {
            "id": "full-agent",
            "name": "Full Agent",
            "description": "Agent with all fields",
            "config": {"model": "opus"},
            "is_builtin": False,
            "created_at": now,
            "updated_at": now
        }

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = None
            mock_db.create_profile.return_value = created_profile
            # Subagents referenced by the import must exist in the target
            # environment, otherwise they are filtered out as ghost agents.
            mock_db.get_all_subagents.return_value = [
                {"id": "subagent-1"},
                {"id": "subagent-2"},
            ]

            request = AgentImportRequest(
                version="1.0",
                type="ai-shuffle-agent",
                agent=AgentImportData(
                    name="Full Agent",
                    description="Agent with all fields",
                    model="opus",
                    provider_models={
                        "__native__": "opus",
                        "provider-1": "gpt-5",
                    },
                    allowed_tools=["Bash", "Read", "Write"],
                    disallowed_tools=["WebFetch"],
                    enabled_agents=["subagent-1", "subagent-2"],
                    ai_tools=AIToolsConfig(image_generation=True, web_search=True),
                    memory="Prefers concise answers.",
                    app_config_tools=True,
                    env={"FOO": "bar"},
                    # Harness-honored knobs — must round-trip
                    effort=effort,
                    max_turns=20,
                    # Legacy SDK-era fields — tolerated on import, but ignored
                    # (setting_sources with only old SDK vocab filters to
                    # nothing and is dropped rather than isolating the agent)
                    thinking_mode="think_harder",
                    max_buffer_size=50000,
                    setting_sources=["env", "file"],
                    enable_file_checkpointing=True,
                )
            )

            await import_profile(request, token="test-token")

            call_kwargs = mock_db.create_profile.call_args[1]
            config = call_kwargs["config"]
            assert config["allowed_tools"] == ["Bash", "Read", "Write"]
            assert config["provider_models"] == {
                "__native__": "opus",
                "provider-1": "gpt-5",
            }
            assert config["disallowed_tools"] == ["WebFetch"]
            assert config["enabled_agents"] == ["subagent-1", "subagent-2"]
            assert config["ai_tools"]["image_generation"] is True
            assert config["memory"] == "Prefers concise answers."
            assert config["app_config_tools"] is True
            assert config["env"] == {"FOO": "bar"}
            # Harness-honored knobs round-trip
            assert config["effort"] == effort
            assert config["max_turns"] == 20
            # Dead SDK-era fields never reach the stored config
            assert "thinking_mode" not in config
            assert "max_buffer_size" not in config
            assert "setting_sources" not in config
            assert "enable_file_checkpointing" not in config


    @pytest.mark.asyncio
    async def test_delete_profile_agent_by_name_match(self):
        """Deleting agent by name when it exists in enabled_agents should work."""
        from app.api.agents import delete_profile_agent

        now = datetime.now(timezone.utc).isoformat()
        profile = {
            "id": "test-profile",
            "name": "Test Profile",
            "config": {"enabled_agents": ["subagent-123"]},
            "is_builtin": False,
            "created_at": now,
            "updated_at": now
        }
        subagent = {
            "id": "subagent-123",
            "name": "My Subagent",  # Name doesn't match ID
            "description": "A subagent",
            "prompt": "Prompt",
            "tools": None,
            "model": None,
            "is_builtin": False,
            "created_at": now,
            "updated_at": now
        }

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile
            # First call for direct ID lookup returns None (agent_name doesn't match an ID)
            # Second call for ID from enabled_agents returns the subagent
            call_count = [0]

            def mock_get_subagent(agent_id):
                call_count[0] += 1
                if agent_id == "My Subagent":
                    return None  # Name lookup fails
                if agent_id == "subagent-123":
                    return subagent  # ID lookup succeeds
                return None

            mock_db.get_subagent.side_effect = mock_get_subagent
            mock_db.update_profile.return_value = profile
            mock_db.delete_subagent.return_value = True
            mock_db.get_automations_for_profile.return_value = []

            result = await delete_profile_agent("test-profile", "My Subagent", token="test-token")

            assert result is None
            # The subagent should be found by matching the name
            mock_db.delete_subagent.assert_called_once_with("subagent-123")


# =============================================================================
# Test ProfileConfig.strict_mcp_config field (Slice F)
# =============================================================================

class TestProfileConfigStrictMcpConfig:
    """Verify strict_mcp_config field on ProfileConfig survives JSON roundtrip."""


    def test_strict_mcp_config_absent_in_json_defaults_false(self):
        """When strict_mcp_config key is absent in persisted JSON, field defaults False."""
        from app.core.models import ProfileConfig

        # Simulate a profile config JSON blob without the new key (pre-upgrade data)
        legacy_data = {"model": "claude-sonnet-4-5", "permission_mode": "default"}
        cfg = ProfileConfig.model_validate(legacy_data)
        assert cfg.strict_mcp_config is False


class TestNewAgentsStreamByDefault:
    """The app seeds no agents, so the first agent a user chats with is always
    one they made. Live streaming (typewriter, gap indicators, stream_delta
    handling) requires ``include_partial_messages`` — with it off the user sees
    dead air for the whole turn and one chunk at turn end — so an agent that
    never states a preference must still stream.
    """


    @staticmethod
    def _runs_streaming(agent_id):
        """What a turn does: the run path (``app.core.query_options``) reads the
        stored config with a default of on."""
        from app.db import database

        return database.get_profile(agent_id)["config"].get("include_partial_messages", True)

    def test_an_agent_with_no_saved_setting_reads_as_it_runs(self, authenticated_client):
        """#1314: the read API reported such an agent as not streaming while
        it ran streaming, so the editor showed the switch off."""
        from app.db import database

        database.create_profile("no-setting", "No setting", None, {"model": "opus"})
        assert self._runs_streaming("no-setting") is True

        detail = authenticated_client.get("/api/v1/agents/no-setting")
        assert detail.status_code == 200
        assert detail.json()["config"]["include_partial_messages"] is True
        listed = {row["id"]: row for row in authenticated_client.get("/api/v1/agents").json()}
        assert listed["no-setting"]["config"]["include_partial_messages"] is True

    def test_reading_then_saving_an_agent_keeps_live_replies_on(self, authenticated_client):
        """#1314: writing back what the read API returned stored an explicit
        off, and the agent's replies stopped arriving until the turn ended."""
        from app.db import database

        database.create_profile("round-trip", "Round trip", None, {"model": "opus"})
        read = authenticated_client.get("/api/v1/agents/round-trip").json()

        saved = authenticated_client.put("/api/v1/agents/round-trip", json={
            "name": read["name"], "description": read["description"], "config": read["config"],
        })

        assert saved.status_code == 200, saved.text
        assert saved.json()["config"]["include_partial_messages"] is True
        assert self._runs_streaming("round-trip") is True

    def test_saving_an_agent_without_the_setting_keeps_live_replies_on(self, authenticated_client):
        """A create or update that never mentions the setting must not store
        an explicit off either."""
        created = authenticated_client.post("/api/v1/agents", json={
            "id": "api-made", "name": "API made", "config": {"model": "opus"},
        })
        assert created.status_code == 201, created.text
        assert created.json()["config"]["include_partial_messages"] is True
        assert self._runs_streaming("api-made") is True

        updated = authenticated_client.put("/api/v1/agents/api-made", json={
            "config": {"model": "opus", "max_turns": 5},
        })
        assert updated.status_code == 200, updated.text
        assert self._runs_streaming("api-made") is True

    def test_an_agent_that_turned_live_replies_off_stays_off(self, authenticated_client):
        """The default must not override a stated choice."""
        from app.db import database

        database.create_profile("opted-out", "Opted out", None, {
            "model": "opus", "include_partial_messages": False,
        })
        read = authenticated_client.get("/api/v1/agents/opted-out").json()
        assert read["config"]["include_partial_messages"] is False

        saved = authenticated_client.put("/api/v1/agents/opted-out", json={"config": read["config"]})

        assert saved.status_code == 200, saved.text
        assert saved.json()["config"]["include_partial_messages"] is False
        assert self._runs_streaming("opted-out") is False


# =============================================================================
# Invoke-grant mode (agent_invoke_mode, ruling A10 addendum 2026-08-16)
# =============================================================================

class TestAgentInvokeMode:
    """agent_invoke_mode must round-trip through config PUT/GET and export/import.

    The interesting case is mode "custom" with an EMPTY allowlist ("may invoke
    no agents") — the import path used to drop it via a truthiness gate.
    """


    @pytest.mark.asyncio
    async def test_update_profile_persists_agent_invoke_mode(self):
        """PUT then GET must return the stored mode + empty allowlist."""
        from app.api.agents import update_profile, get_profile
        from app.core.models import ProfileUpdate, ProfileConfig

        profile = sample_profile()
        stored_config = {
            "model": "sonnet",
            "agent_invoke_mode": "custom",
            "enabled_agents": [],
        }
        updated_profile = {**profile, "config": stored_config}

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile
            mock_db.update_profile.return_value = updated_profile

            request = ProfileUpdate(
                config=ProfileConfig(
                    model="sonnet", agent_invoke_mode="custom", enabled_agents=[]
                )
            )
            result = await update_profile("test-profile", request, token="test-token")

            assert result["config"]["agent_invoke_mode"] == "custom"
            assert result["config"]["enabled_agents"] == []
            # The mode must actually be handed to the DB layer, not dropped.
            saved = mock_db.update_profile.call_args[1]["config"]
            assert saved["agent_invoke_mode"] == "custom"
            assert saved["enabled_agents"] == []

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = updated_profile
            mock_request = create_mock_request()
            fetched = await get_profile(mock_request, "test-profile", token="test-token")
            assert fetched["config"]["agent_invoke_mode"] == "custom"


    @pytest.mark.asyncio
    async def test_import_preserves_custom_mode_with_empty_allowlist(self):
        """mode 'custom' + empty allowlist must survive import (was dropped)."""
        from app.api.agents import import_profile
        from app.core.models import AgentImportRequest, AgentImportData

        now = datetime.now(timezone.utc).isoformat()

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = None
            mock_db.get_all_subagents.return_value = []
            mock_db.create_profile.side_effect = lambda **kw: {
                "id": kw["profile_id"],
                "name": kw["name"],
                "description": kw["description"],
                "config": kw["config"],
                "is_builtin": False,
                "created_at": now,
                "updated_at": now,
            }

            request = AgentImportRequest(
                version="1.0",
                type="ai-shuffle-agent",
                agent=AgentImportData(
                    name="Sealed Agent",
                    model="sonnet",
                    enabled_agents=[],
                    agent_invoke_mode="custom",
                ),
            )

            result = await import_profile(request, token="test-token")

            assert result["config"]["agent_invoke_mode"] == "custom"
            assert result["config"]["enabled_agents"] == []

    @pytest.mark.asyncio
    async def test_import_without_mode_keeps_legacy_behavior(self):
        """No mode in the file -> no mode key, empty allowlist still dropped."""
        from app.api.agents import import_profile
        from app.core.models import AgentImportRequest, AgentImportData

        now = datetime.now(timezone.utc).isoformat()

        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = None
            mock_db.get_all_subagents.return_value = []
            mock_db.create_profile.side_effect = lambda **kw: {
                "id": kw["profile_id"],
                "name": kw["name"],
                "description": kw["description"],
                "config": kw["config"],
                "is_builtin": False,
                "created_at": now,
                "updated_at": now,
            }

            request = AgentImportRequest(
                version="1.0",
                type="ai-shuffle-agent",
                agent=AgentImportData(name="Legacy Agent", model="sonnet", enabled_agents=[]),
            )

            result = await import_profile(request, token="test-token")

            assert "agent_invoke_mode" not in result["config"]
            assert "enabled_agents" not in result["config"]

    # --- Subagents "None" -------------------------------------------------


    @pytest.mark.asyncio
    async def test_export_then_import_keeps_none_and_drops_any_selection(self):
        import json
        from app.api.agents import export_profile, import_profile
        from app.core.models import AgentImportRequest

        now = datetime.now(timezone.utc).isoformat()
        profile = {**sample_profile(), "config": {"agent_invoke_mode": "none", "enabled_agents": []}}
        with patch("app.api.agents.database") as mock_db, \
                patch("app.api.agents.get_api_user_from_request", return_value=None):
            mock_db.get_profile.return_value = profile
            body = json.loads((await export_profile(
                create_mock_request(), "test-profile", token="test-token")).body)
        assert body["agent"]["agent_invoke_mode"] == "none"

        # A hand-edited file may still carry ids; None keeps no selection.
        body["agent"]["enabled_agents"] = ["test-subagent"]
        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = None
            mock_db.get_all_subagents.return_value = [sample_subagent()]
            mock_db.create_profile.side_effect = lambda **kw: {
                "id": kw["profile_id"], "name": kw["name"], "description": kw["description"],
                "config": kw["config"], "is_builtin": False, "created_at": now, "updated_at": now,
            }
            result = await import_profile(AgentImportRequest(**body), token="test-token")
        assert result["config"]["agent_invoke_mode"] == "none"
        assert result["config"]["enabled_agents"] == []

    @pytest.mark.asyncio
    async def test_old_export_with_a_selection_still_imports(self):
        """A file from before None (no mode, a list) imports as before."""
        from app.api.agents import import_profile
        from app.core.models import AgentImportRequest

        now = datetime.now(timezone.utc).isoformat()
        old_file = {
            "version": "1.0", "type": "ai-shuffle-agent",
            "agent": {"name": "Old Agent", "enabled_agents": ["test-subagent"]},
        }
        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = None
            mock_db.get_all_subagents.return_value = [sample_subagent()]
            mock_db.create_profile.side_effect = lambda **kw: {
                "id": kw["profile_id"], "name": kw["name"], "description": kw["description"],
                "config": kw["config"], "is_builtin": False, "created_at": now, "updated_at": now,
            }
            result = await import_profile(AgentImportRequest(**old_file), token="test-token")
        assert "agent_invoke_mode" not in result["config"]
        assert result["config"]["enabled_agents"] == ["test-subagent"]

    @pytest.mark.asyncio
    async def test_legacy_enable_endpoint_turns_none_into_selected_only(self):
        """Granting one agent through the old endpoint must take effect."""
        from app.api.agents import enable_subagent

        profile = {**sample_profile(), "config": {"agent_invoke_mode": "none", "enabled_agents": []}}
        with patch("app.api.agents.database") as mock_db:
            mock_db.get_profile.return_value = profile
            mock_db.get_subagent.return_value = sample_subagent()
            await enable_subagent("test-profile", "test-subagent", token="test-token")
            saved = mock_db.update_profile.call_args[1]["config"]
        assert saved["agent_invoke_mode"] == "custom"
        assert saved["enabled_agents"] == ["test-subagent"]

    @pytest.mark.asyncio
    async def test_mention_autocomplete_is_empty_under_none(self):
        from app.api.agents import get_all_available_subagents

        profile = {**sample_profile(), "config": {"agent_invoke_mode": "none", "enabled_agents": ["test-subagent"]}}
        with patch("app.api.agents.database") as mock_db, \
                patch("app.api.agents.get_api_user_from_request", return_value=None):
            mock_db.get_profile.return_value = profile
            mock_db.get_subagent.return_value = sample_subagent()
            result = await get_all_available_subagents(
                create_mock_request(), "test-profile", project_id=None, worktree_id=None,
                search="", limit=30, token="test-token")
        assert result == []


# =============================================================================
# API users' assigned agents (profile_ids) on the per-agent endpoints
# =============================================================================

@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["get_profile_agents", "get_enabled_agents", "export_profile"])
async def test_assigned_agent_passes_the_access_check(endpoint):
    """An agent in the API user's ``profile_ids`` is reachable (here the
    missing profile then 404s — past the 403 gate)."""
    from app.api import agents

    with patch("app.api.agents.database") as mock_db, \
            patch("app.api.agents.get_api_user_from_request",
                  return_value={"id": "u1", "profile_ids": ["other", "test-profile"]}):
        mock_db.get_profile.return_value = None
        with pytest.raises(HTTPException) as exc_info:
            await getattr(agents, endpoint)(create_mock_request(), "test-profile", token="t")
    assert exc_info.value.status_code == 404

@pytest.mark.asyncio
async def test_normal_agent_put_preserves_unrepresented_identity_and_custom_config():
    from app.api.agents import update_profile
    from app.core.models import ProfileUpdate, ProfileConfig
    existing = {**sample_profile(), "config": {"model": "sonnet", "allowed_tools": ["Read"],
                "avatar_id": "robot", "custom_extension": {"keep": True}}}
    with patch("app.api.agents.database") as mocked:
        mocked.get_profile.return_value = existing
        mocked.update_profile.return_value = existing
        await update_profile("test-profile", ProfileUpdate(config=ProfileConfig(model="opus")), token="t")
    written = mocked.update_profile.call_args.kwargs["config"]
    assert written["avatar_id"] == "robot" and written["custom_extension"] == {"keep": True}
    assert written["model"] == "opus" and "allowed_tools" not in written


@pytest.mark.parametrize("invalid_name", ["", "🌿" * 101])
def test_http_agent_update_rejects_invalid_name(authenticated_client, invalid_name):
    from app.db import database

    database.create_profile("garden", "Garden", "Original", {})
    response = authenticated_client.put(
        "/api/v1/agents/garden", json={"name": invalid_name, "description": "Changed"}
    )
    assert response.status_code == 422, response.text
    stored = database.get_profile("garden")
    assert (stored["name"], stored["description"]) == ("Garden", "Original")
    listing = authenticated_client.get("/api/v1/agents")
    assert listing.status_code == 200
    assert any(row["name"] == "Garden" for row in listing.json())


def test_http_agent_import_can_rename_a_legacy_export(authenticated_client):
    response = authenticated_client.post("/api/v1/agents/import", json={
        "version": "1.0", "type": "ai-shuffle-agent", "agent": {"name": "a" * 101},
        "new_name": "Rescued export",
    })
    assert response.status_code == 201, response.text
    assert response.json()["name"] == "Rescued export"


def test_http_nested_agent_writes_reject_invalid_name(authenticated_client):
    from app.db import database

    database.create_profile("garden", "Garden", None, {})
    path = "/api/v1/agents/garden/agents"
    valid = {"name": "Bee", "description": "Original", "prompt": "Pollinate"}
    created = authenticated_client.post(path, json=valid)
    assert created.status_code == 201, created.text
    invalid = {**valid, "name": "🌿" * 101, "description": "Edited"}
    assert authenticated_client.post(path, json=invalid).status_code == 422
    assert authenticated_client.put(f"{path}/bee", json=invalid).status_code == 422
    assert database.get_subagent("bee")["description"] == "Original"
    listing = authenticated_client.get("/api/v1/agents")
    assert listing.status_code == 200
    assert next(row for row in listing.json() if row["id"] == "bee")["name"] == "Bee"


def test_http_create_derives_addressable_bounded_ids(authenticated_client):
    path = "/api/v1/agents"
    for name, expected_id in [("🌿" * 100, "agent"), ("a" * 100, "a" * 50), ("a" * 100, "a" * 48 + "-1")]:
        created = authenticated_client.post(path, json={"name": name, "config": {}})
        assert created.status_code == 201, created.text
        assert created.json()["id"] == expected_id
        assert authenticated_client.get(f"{path}/{expected_id}").json()["name"] == name

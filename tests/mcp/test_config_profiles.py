"""
Unit tests for MCP profile config tools (_create_profile_tools).

Covers listProfiles, getProfile, createProfile, updateProfile, and deleteProfile.
The database layer is mocked at the function level (app.db.database.*) so no
real DB connection is needed. Mirrors the style of test_config_subagents.py.
"""

import pytest
from unittest.mock import patch

from app.mcp.config_profiles import _create_profile_tools
from tests.mcp.tool_helpers import get_tool, tool_result_json


# =============================================================================
# Helpers
# =============================================================================

def _make_profile(**kwargs) -> dict:
    """Return a minimal profile row dict, overridable via kwargs."""
    defaults = {
        "id": "test-profile",
        "name": "Test Profile",
        "description": None,
        "is_builtin": False,
        "config": {},
        "mcp_tools": [],
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    defaults.update(kwargs)
    return defaults


# =============================================================================
# Fixtures
# =============================================================================

@pytest.fixture
def admin_tools():
    """Tool list created with is_admin=True."""
    return _create_profile_tools(is_admin=True)


@pytest.fixture
def non_admin_tools():
    """Tool list created with is_admin=False."""
    return _create_profile_tools(is_admin=False)


# =============================================================================
# listProfiles
# =============================================================================


# =============================================================================
# getProfile
# =============================================================================

class TestGetProfile:


    @pytest.mark.asyncio
    async def test_get_profile_hides_the_builtin_defaults_record(self, admin_tools):
        profile = _make_profile(
            id="general-purpose", is_builtin=True,
            config={"model": "opus", "builtin_defaults": {"revision": 1, "sha256": {}}},
        )
        tool = get_tool(admin_tools, "getProfile")
        with patch("app.db.database.get_profile", return_value=profile):
            result = await tool.handler({"profile_id": "general-purpose"})
        body = tool_result_json(result)
        assert body["config"] == {"model": "opus"}
        assert "builtin_defaults" in profile["config"]  # the stored row is not mutated

    @pytest.mark.asyncio
    async def test_get_profile_serializes_datetime_fields(self, admin_tools):
        """Regression: the DB layer returns real datetime objects (psycopg),
        so the result serializer must ISO-normalize them rather than crash with
        'Object of type datetime is not JSON serializable'."""
        from datetime import datetime, timezone

        profile = _make_profile(
            id="dt-profile",
            created_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
            updated_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
        )
        tool = get_tool(admin_tools, "getProfile")
        with patch("app.db.database.get_profile", return_value=profile):
            result = await tool.handler({"profile_id": "dt-profile"})
        body = tool_result_json(result)
        assert body["id"] == "dt-profile"
        assert body["created_at"].startswith("2026-01-02T03:04:05")


# =============================================================================
# createProfile
# =============================================================================

class TestCreateProfile:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("action", ["create", "update"])
    async def test_invalid_name_never_reaches_profile_write(self, admin_tools, action):
        tool = get_tool(admin_tools, action + "Profile")
        with patch(f"app.db.database.{action}_profile") as write:
            result = await tool.handler({"profile_id": "existing", "name": "🌿" * 101,
                                         "description": "Original", "prompt": "Hello"})
        body = tool_result_json(result)
        assert body["success"] is False
        assert "1 and 100 characters" in body["error"]
        write.assert_not_called()


    @pytest.mark.asyncio
    async def test_create_profile_with_system_prompt_content_stores_custom(self, admin_tools):
        tool = get_tool(admin_tools, "createProfile")
        with patch("app.db.database.get_profile", return_value=None), \
             patch("app.db.database.create_profile") as mock_create:
            mock_create.return_value = _make_profile(
                id="custom-prompt-profile",
                name="Custom Prompt Profile",
            )
            result = await tool.handler({
                "name": "Custom Prompt Profile",
                "system_prompt_content": "You are a code reviewer.",
            })
        body = tool_result_json(result)
        assert body["success"] is True
        # Verify create_profile was called with the correct config
        _, kwargs = mock_create.call_args
        # The retired environment switch is never written.
        assert kwargs["config"]["system_prompt"] == {
            "type": "custom", "content": "You are a code reviewer.",
        }

    @pytest.mark.asyncio
    async def test_create_profile_with_system_prompt_append_stores_preset(self, admin_tools):
        tool = get_tool(admin_tools, "createProfile")
        with patch("app.db.database.get_profile", return_value=None), \
             patch("app.db.database.create_profile") as mock_create:
            mock_create.return_value = _make_profile(
                id="append-prompt-profile",
                name="Append Prompt Profile",
            )
            result = await tool.handler({
                "name": "Append Prompt Profile",
                "system_prompt_append": "Always use Python 3.",
            })
        body = tool_result_json(result)
        assert body["success"] is True
        _, kwargs = mock_create.call_args
        sp = kwargs["config"]["system_prompt"]
        assert sp["type"] == "preset"
        assert sp["append"] == "Always use Python 3."

    @pytest.mark.asyncio
    async def test_create_profile_duplicate_id_rejected(self, admin_tools):
        existing = _make_profile(id="dup-profile", name="Dup Profile")
        tool = get_tool(admin_tools, "createProfile")
        # First call finds no conflict, second call finds existing profile
        with patch("app.db.database.get_profile", return_value=existing):
            result = await tool.handler({"name": "Dup Profile"})
        body = tool_result_json(result)
        assert body["success"] is False
        assert "already exists" in body["error"]

    @pytest.mark.asyncio
    async def test_create_profile_requires_admin(self, non_admin_tools):
        tool = get_tool(non_admin_tools, "createProfile")
        result = await tool.handler({"name": "Admin Only"})
        body = tool_result_json(result)
        assert body["success"] is False
        assert "admin" in body["error"].lower()


# =============================================================================
# updateProfile
# =============================================================================

class TestUpdateProfile:

    @pytest.mark.asyncio
    async def test_update_profile_allowed_tools(self, admin_tools):
        original = _make_profile(id="update-allowed", name="Update Allowed", config={})
        tool = get_tool(admin_tools, "updateProfile")

        # Set a whitelist
        with patch("app.db.database.get_profile", return_value=original), \
             patch("app.db.database.update_profile") as mock_update:
            mock_update.return_value = _make_profile(
                id="update-allowed",
                name="Update Allowed",
                config={"allowed_tools": ["Read", "Grep"]},
            )
            result = await tool.handler({
                "profile_id": "update-allowed",
                "allowed_tools": ["Read", "Grep"],
            })
        body = tool_result_json(result)
        assert body["success"] is True
        _, kwargs = mock_update.call_args
        assert kwargs["config"]["allowed_tools"] == ["Read", "Grep"]

        # Clearing the list on a profile in "all" mode keeps every tool.
        stamped = _make_profile(
            id="update-allowed", name="Update Allowed",
            config={"tool_selection_mode": "all", "allowed_tools": ["Read"]},
        )
        with patch("app.db.database.get_profile", return_value=stamped), \
             patch("app.db.database.update_profile") as mock_update2:
            mock_update2.return_value = stamped
            result2 = await tool.handler({
                "profile_id": "update-allowed",
                "allowed_tools": [],
            })
        body2 = tool_result_json(result2)
        assert body2["success"] is True
        _, kwargs2 = mock_update2.call_args
        assert kwargs2["config"]["allowed_tools"] == []
        assert kwargs2["config"]["tool_selection_mode"] == "all"

        # On a profile with no saved mode an empty list would read as "none"
        # (no tools), so the "clear" call is refused rather than stripping it.
        with patch("app.db.database.get_profile", return_value=original), \
             patch("app.db.database.update_profile") as mock_update3:
            result3 = await tool.handler({
                "profile_id": "update-allowed",
                "allowed_tools": [],
            })
        body3 = tool_result_json(result3)
        assert body3["success"] is False
        assert "tool_selection_mode" in body3["error"]
        mock_update3.assert_not_called()


    @pytest.mark.asyncio
    async def test_update_profile_ignores_run_binding_fields(self, admin_tools):
        """Model, effort and permission mode belong to a session, not an agent
        (v79) — the tool must not write them into an agent's config even if a
        model names them."""
        original = _make_profile(id="update-binding", name="Update Binding", config={})
        tool = get_tool(admin_tools, "updateProfile")
        with patch("app.db.database.get_profile", return_value=original),              patch("app.db.database.update_profile") as mock_update:
            mock_update.return_value = _make_profile(
                id="update-binding",
                name="Update Binding",
                config={"max_turns": 3},
            )
            result = await tool.handler({
                "profile_id": "update-binding",
                "max_turns": 3,
                "model": "claude-haiku-4-20250514",
                "permission_mode": "auto",
                "effort": "high",
            })
        body = tool_result_json(result)
        assert body["success"] is True
        cfg = mock_update.call_args[1]["config"]
        assert cfg["max_turns"] == 3
        assert "model" not in cfg
        assert "permission_mode" not in cfg
        assert "effort" not in cfg


    @pytest.mark.asyncio
    async def test_update_profile_no_system_prompt_args_preserves_existing(self, admin_tools):
        original = _make_profile(
            id="sp-preserve",
            name="SP Preserve",
            config={"system_prompt": {"type": "custom", "content": "abc"}},
        )
        tool = get_tool(admin_tools, "updateProfile")
        with patch("app.db.database.get_profile", return_value=original), \
             patch("app.db.database.update_profile") as mock_update:
            mock_update.return_value = _make_profile(
                id="sp-preserve",
                name="SP Preserve",
                config={
                    "model": "claude-haiku-4-20250514",
                    "system_prompt": {"type": "custom", "content": "abc"},
                },
            )
            result = await tool.handler({
                "profile_id": "sp-preserve",
                "max_turns": 4,
            })
        body = tool_result_json(result)
        assert body["success"] is True
        # Inspect the config kwarg passed to update_profile — system_prompt must be unchanged
        _, kwargs = mock_update.call_args
        sp = kwargs["config"]["system_prompt"]
        assert sp["type"] == "custom"
        assert sp["content"] == "abc"


    @pytest.mark.asyncio
    async def test_update_profile_requires_admin(self, non_admin_tools):
        tool = get_tool(non_admin_tools, "updateProfile")
        result = await tool.handler({
            "profile_id": "admin-update-check",
            "model": "claude-haiku-4-20250514",
        })
        body = tool_result_json(result)
        assert body["success"] is False
        assert "admin" in body["error"].lower()

    @pytest.mark.asyncio
    async def test_update_profile_allows_builtin(self, admin_tools):
        """Built-in profiles remain editable via MCP (mirrors REST behavior)."""
        builtin = _make_profile(
            id="claude-code",
            name="Claude Code",
            is_builtin=True,
            config={"max_turns": 2},
        )
        updated_row = _make_profile(
            id="claude-code",
            name="Claude Code",
            is_builtin=True,
            config={"max_turns": 9},
        )
        tool = get_tool(admin_tools, "updateProfile")
        with patch("app.db.database.get_profile", return_value=builtin), \
             patch("app.db.database.update_profile", return_value=updated_row) as mock_update:
            result = await tool.handler({
                "profile_id": "claude-code",
                "max_turns": 9,
            })
        body = tool_result_json(result)
        assert body["success"] is True
        assert "max_turns" in body["updated_fields"]
        # Confirm allow_builtin=True was passed through to the DB layer
        _, kwargs = mock_update.call_args
        assert kwargs.get("allow_builtin") is True


# =============================================================================
# tool_selection_mode (create + update)
# =============================================================================

class TestToolSelectionMode:
    @pytest.mark.asyncio
    async def test_update_switches_mode_and_list_together(self, admin_tools):
        original = _make_profile(
            id="overseer", config={"tool_selection_mode": "all", "system_prompt": {"type": "preset"}},
        )
        names = ["Read", "mcp__chat-access__RequestChatAccess"]
        tool = get_tool(admin_tools, "updateProfile")
        with patch("app.db.database.get_profile", return_value=original), \
             patch("app.db.database.update_profile", return_value=original) as mock_update:
            result = await tool.handler({
                "profile_id": "overseer",
                "tool_selection_mode": "allow",
                "allowed_tools": names,
            })
        body = tool_result_json(result)
        assert body["success"] is True
        assert set(body["updated_fields"]) >= {"tool_selection_mode", "allowed_tools"}
        config = mock_update.call_args.kwargs["config"]
        assert config["tool_selection_mode"] == "allow"
        assert config["allowed_tools"] == names
        assert config["system_prompt"] == {"type": "preset"}


    @pytest.mark.asyncio
    async def test_update_refuses_empty_allow_list_in_allow_mode(self, admin_tools):
        """The footgun: "Pass [] to clear" on an allow-mode profile removed every tool."""
        original = _make_profile(
            id="overseer", config={"tool_selection_mode": "allow", "allowed_tools": ["Read"]},
        )
        tool = get_tool(admin_tools, "updateProfile")
        with patch("app.db.database.get_profile", return_value=original), \
             patch("app.db.database.update_profile") as mock_update:
            result = await tool.handler({"profile_id": "overseer", "allowed_tools": []})
        body = tool_result_json(result)
        assert body["success"] is False
        text = body["error"]
        assert "no tools at all" in text and "'all'" in text and "'none'" in text
        mock_update.assert_not_called()


    @pytest.mark.asyncio
    async def test_update_none_mode_with_empty_list_is_deliberate(self, admin_tools):
        original = _make_profile(
            id="p", config={"tool_selection_mode": "allow", "allowed_tools": ["Read"]},
        )
        tool = get_tool(admin_tools, "updateProfile")
        with patch("app.db.database.get_profile", return_value=original), \
             patch("app.db.database.update_profile", return_value=original) as mock_update:
            result = await tool.handler({
                "profile_id": "p", "tool_selection_mode": "none", "allowed_tools": [],
            })
        assert tool_result_json(result)["success"] is True
        assert mock_update.call_args.kwargs["config"]["tool_selection_mode"] == "none"

    @pytest.mark.asyncio
    async def test_update_rename_still_works_on_an_allow_profile_with_nothing_ticked(self, admin_tools):
        original = _make_profile(
            id="p", config={"tool_selection_mode": "allow", "allowed_tools": []},
        )
        tool = get_tool(admin_tools, "updateProfile")
        with patch("app.db.database.get_profile", return_value=original), \
             patch("app.db.database.update_profile", return_value=original) as mock_update:
            result = await tool.handler({"profile_id": "p", "name": "Renamed"})
        assert tool_result_json(result)["success"] is True
        mock_update.assert_called_once()

    @pytest.mark.asyncio
    async def test_update_rejects_unknown_mode(self, admin_tools):
        tool = get_tool(admin_tools, "updateProfile")
        with patch("app.db.database.get_profile") as mock_get:
            result = await tool.handler({"profile_id": "p", "tool_selection_mode": "some"})
        assert "Invalid tool_selection_mode" in tool_result_json(result)["error"]
        mock_get.assert_not_called()


    @pytest.mark.asyncio
    async def test_create_stamps_the_mode(self, admin_tools):
        tool = get_tool(admin_tools, "createProfile")
        names = ["mcp__chat-access__RequestChatAccess"]
        with patch("app.db.database.get_profile", return_value=None), \
             patch("app.db.database.create_profile", return_value=_make_profile()) as mock_create:
            result = await tool.handler({
                "name": "Scoped", "tool_selection_mode": "allow", "allowed_tools": names,
            })
        assert tool_result_json(result)["success"] is True
        config = mock_create.call_args.kwargs["config"]
        assert config["tool_selection_mode"] == "allow"
        assert config["allowed_tools"] == names

    @pytest.mark.asyncio
    @pytest.mark.parametrize("args", [
        {"tool_selection_mode": "allow"},
        {"tool_selection_mode": "allow", "allowed_tools": []},
        # Blank names are dropped at runtime, so these also mean "no tools";
        # the second infers allow mode from the non-empty raw list.
        {"tool_selection_mode": "allow", "allowed_tools": ["", " "]},
        {"allowed_tools": ["", " "]},
    ])
    async def test_create_refuses_allow_mode_with_nothing_listed(self, admin_tools, args):
        tool = get_tool(admin_tools, "createProfile")
        with patch("app.db.database.get_profile", return_value=None), \
             patch("app.db.database.create_profile") as mock_create:
            result = await tool.handler({"name": "Empty", **args})
        assert tool_result_json(result)["success"] is False
        mock_create.assert_not_called()


# =============================================================================
# deleteProfile
# =============================================================================

class TestDeleteProfile:
    @pytest.mark.asyncio
    async def test_delete_profile_requires_confirm(self, admin_tools):
        tool = get_tool(admin_tools, "deleteProfile")
        # Without confirm key at all
        result = await tool.handler({"profile_id": "del-no-confirm"})
        body = tool_result_json(result)
        assert body["success"] is False
        assert "confirm" in body["error"].lower()

        # With confirm=False explicitly
        result2 = await tool.handler({
            "profile_id": "del-no-confirm",
            "confirm": False,
        })
        body2 = tool_result_json(result2)
        assert body2["success"] is False
        assert "confirm" in body2["error"].lower()


    @pytest.mark.asyncio
    async def test_delete_profile_rejects_builtin(self, admin_tools):
        builtin = _make_profile(id="builtin-del", name="Builtin Del", is_builtin=True)
        tool = get_tool(admin_tools, "deleteProfile")
        with patch("app.db.database.get_profile", return_value=builtin):
            result = await tool.handler({
                "profile_id": "builtin-del",
                "confirm": True,
            })
        body = tool_result_json(result)
        assert body["success"] is False
        assert "built-in" in body["error"].lower()


    @pytest.mark.asyncio
    async def test_delete_profile_blocked_by_automation(self, admin_tools):
        profile = _make_profile(id="del-blocked", name="Del Blocked")
        automations = [{"name": "Nightly Sync"}, {"name": "Weekly Report"}]
        tool = get_tool(admin_tools, "deleteProfile")
        with patch("app.db.database.get_profile", return_value=profile), \
             patch("app.db.database.get_automations_for_profile", return_value=automations), \
             patch("app.db.database.delete_profile") as mock_delete:
            result = await tool.handler({"profile_id": "del-blocked", "confirm": True})
        body = tool_result_json(result)
        assert body["success"] is False
        assert "2 automation(s)" in body["error"]
        assert "Nightly Sync" in body["error"]
        assert "Weekly Report" in body["error"]
        mock_delete.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_profile_requires_admin(self, non_admin_tools):
        tool = get_tool(non_admin_tools, "deleteProfile")
        result = await tool.handler({
            "profile_id": "admin-del-check",
            "confirm": True,
        })
        body = tool_result_json(result)
        assert body["success"] is False
        assert "admin" in body["error"].lower()

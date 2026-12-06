"""The agent editor's "Vault" group (mcp__chat-access__*).

``query_options`` attaches the vault server only when one of its tool
names is permitted by the agent's lists. An agent in "Allow only selected"
mode therefore needs those names in ``allowed_tools`` to get Vault —
which it could not get while the picker had no group to tick them in.
"""

from unittest.mock import patch


from app.core.session_modes import CHAT_MODE_RESOURCE_TOOLS


def _build(tmp_path, config):
    import app.core.query_options as qo

    profile = {"id": "p", "config": {
        "model": "sonnet", "tools_preset": "claude_code", "cwd": str(tmp_path), **config,
    }}
    session = {"id": "s", "mode": "code", "project_id": "project"}
    with patch.object(qo.database, "get_session", return_value=session), \
            patch.object(qo, "get_security_instructions", return_value=""):
        options, _ = qo.build_options_from_profile(
            profile=profile, session_id="s", overrides={"cwd": str(tmp_path)},
        )
    return options


def test_allow_mode_without_vault_names_gets_no_vault_access(tmp_path):
    """The reported defect: an allow-list agent silently has no RequestChatAccess."""
    options = _build(tmp_path, {"tool_selection_mode": "allow", "allowed_tools": ["Read", "Grep"]})
    assert "chat-access" not in options.mcp_servers
    assert not set(CHAT_MODE_RESOURCE_TOOLS).intersection(options.allowed_tools)


def test_allow_mode_with_only_some_vault_names_attaches_just_those(tmp_path):
    picked = ["mcp__chat-access__RequestChatAccess", "mcp__chat-access__ChatResources"]
    options = _build(tmp_path, {"tool_selection_mode": "allow", "allowed_tools": ["Read", *picked]})
    assert "chat-access" in options.mcp_servers
    granted = set(CHAT_MODE_RESOURCE_TOOLS).intersection(options.allowed_tools)
    assert granted == set(picked)


def test_disallowing_the_group_removes_vault(tmp_path):
    options = _build(tmp_path, {
        "tool_selection_mode": "disallow",
        "disallowed_tools": list(CHAT_MODE_RESOURCE_TOOLS),
    })
    assert "chat-access" not in options.mcp_servers

"""Worktree lifecycle tools are no longer part of the app's agent tool surface.

Branch checkout creation remains available through the normal session intake
paths. Agents cannot create or clean up worktrees through dedicated tools.
"""

import pytest

from tests.mcp.tool_helpers import builtin_tools_by_name


def _handlers(session_id, project_id):
    return builtin_tools_by_name(session_id, project_id=project_id)


@pytest.mark.parametrize("project_id", ["proj-1", None])
@pytest.mark.parametrize("session_id", ["s-enter", None])
def test_worktree_tools_are_not_registered(mock_db, session_id, project_id):
    handlers = _handlers(session_id, project_id)
    assert "EnterWorktree" not in handlers
    assert "ExitWorktree" not in handlers


def test_cli_cannot_restore_worktree_tools():
    from app.core.provider.harness_adapter import DELEGATED_BANNED_TOOLS

    assert "EnterWorktree" in DELEGATED_BANNED_TOOLS
    assert "ExitWorktree" in DELEGATED_BANNED_TOOLS

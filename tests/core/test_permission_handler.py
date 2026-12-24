"""
Unit tests for permission handler module.

Tests cover:
- PermissionDecision enum
- PermissionRequest dataclass
- PermissionRule matching logic (pattern matching for all tool types)
- PermissionHandler queue management
- Permission request/response workflow
- Rule creation and auto-resolution
- Session and profile rule management
- Timeout handling
- Cancellation of pending requests
- Edge cases and error paths

This is security-critical code - comprehensive coverage is essential.
"""

import asyncio
import pytest
from unittest.mock import AsyncMock, patch

from app.core.permission_handler import PermissionDecision, PermissionRequest, PermissionRule, PermissionHandler


async def _wait_until(condition, timeout=10.0):
    """Poll ``condition`` until it holds; fail if it never does.

    ``request_permission`` creates the durable row in a worker thread before it
    broadcasts, and the connector funnel after it may import the connector
    stack on first use, so a fixed sleep only passed on an idle machine.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        if loop.time() >= deadline:
            raise AssertionError("condition never became true")
        await asyncio.sleep(0.01)


# =============================================================================
# Enum Tests
# =============================================================================


# =============================================================================
# PermissionRequest Tests
# =============================================================================


# =============================================================================
# PermissionRule Tests
# =============================================================================

class TestPermissionRule:
    """Test PermissionRule dataclass and matching logic."""


    def test_matches_tool_name_exact(self):
        """Should match when tool name matches exactly."""
        rule = PermissionRule(
            id="rule-1",
            session_id=None,
            profile_id=None,
            tool_name="Bash",
            tool_pattern=None,
            decision=PermissionDecision.ALLOW
        )

        assert rule.matches("Bash", {"command": "ls"})
        assert not rule.matches("Read", {"file_path": "/test"})

    def test_matches_wildcard_tool_name(self):
        """Should match all tools when tool_name is '*'."""
        rule = PermissionRule(
            id="rule-1",
            session_id=None,
            profile_id=None,
            tool_name="*",
            tool_pattern=None,
            decision=PermissionDecision.ALLOW
        )

        assert rule.matches("Bash", {"command": "ls"})
        assert rule.matches("Read", {"file_path": "/test"})
        assert rule.matches("AnyTool", {"foo": "bar"})

    def test_matches_without_pattern(self):
        """Should match any input when no pattern specified."""
        rule = PermissionRule(
            id="rule-1",
            session_id=None,
            profile_id=None,
            tool_name="Bash",
            tool_pattern=None,
            decision=PermissionDecision.ALLOW
        )

        assert rule.matches("Bash", {"command": "any command"})
        assert rule.matches("Bash", {"command": "npm install"})
        assert rule.matches("Bash", {})

    def test_matches_bash_command_pattern(self):
        """Should match Bash commands using fnmatch pattern."""
        rule = PermissionRule(
            id="rule-1",
            session_id=None,
            profile_id=None,
            tool_name="Bash",
            tool_pattern="npm *",
            decision=PermissionDecision.ALLOW
        )

        assert rule.matches("Bash", {"command": "npm install"})
        assert rule.matches("Bash", {"command": "npm run build"})
        assert not rule.matches("Bash", {"command": "yarn install"})
        assert not rule.matches("Bash", {"command": "git status"})


    def test_matches_read_file_path_pattern(self):
        """Should match Read tool using file_path pattern."""
        rule = PermissionRule(
            id="rule-1",
            session_id=None,
            profile_id=None,
            tool_name="Read",
            tool_pattern="/home/user/*",
            decision=PermissionDecision.ALLOW
        )

        assert rule.matches("Read", {"file_path": "/home/user/test.txt"})
        assert rule.matches("Read", {"file_path": "/home/user/config.json"})
        assert not rule.matches("Read", {"file_path": "/etc/passwd"})


    def test_matches_webfetch_url_pattern(self):
        """Should match WebFetch tool using URL pattern."""
        rule = PermissionRule(
            id="rule-1",
            session_id=None,
            profile_id=None,
            tool_name="WebFetch",
            tool_pattern="https://api.github.com/*",
            decision=PermissionDecision.ALLOW
        )

        assert rule.matches("WebFetch", {"url": "https://api.github.com/users"})
        assert rule.matches("WebFetch", {"url": "https://api.github.com/repos/foo/bar"})
        assert not rule.matches("WebFetch", {"url": "https://malicious.com/attack"})

    def test_matches_generic_tool_any_string_value(self):
        """Should match generic tools against any string value in input."""
        rule = PermissionRule(
            id="rule-1",
            session_id=None,
            profile_id=None,
            tool_name="CustomTool",
            tool_pattern="safe_*",
            decision=PermissionDecision.ALLOW
        )

        # Should match any string value
        assert rule.matches("CustomTool", {"arg1": "safe_value"})
        assert rule.matches("CustomTool", {"other": "foo", "arg2": "safe_operation"})
        assert not rule.matches("CustomTool", {"arg1": "unsafe_value"})


    def test_matches_missing_command_key(self):
        """Should handle missing expected keys in tool input."""
        rule = PermissionRule(
            id="rule-1",
            session_id=None,
            profile_id=None,
            tool_name="Bash",
            tool_pattern="npm *",
            decision=PermissionDecision.ALLOW
        )

        # No command key
        assert not rule.matches("Bash", {"other_key": "value"})

    def test_matches_uses_path_key_for_file_tools(self):
        """Should check both file_path and path for file-related tools."""
        rule = PermissionRule(
            id="rule-1",
            session_id=None,
            profile_id=None,
            tool_name="Glob",
            tool_pattern="/test/*",
            decision=PermissionDecision.ALLOW
        )

        # Glob uses 'path' not 'file_path'
        assert rule.matches("Glob", {"path": "/test/dir"})
        # Also works with file_path for compatibility
        assert rule.matches("Glob", {"file_path": "/test/dir"})


# =============================================================================
# PermissionHandler Tests
# =============================================================================

class TestPermissionHandler:
    """Test PermissionHandler class."""

    @pytest.fixture
    def handler(self):
        """Create a fresh PermissionHandler for each test."""
        return PermissionHandler()

    @pytest.fixture
    def mock_broadcast(self):
        """Create a mock broadcast function."""
        return AsyncMock()

    # -------------------------------------------------------------------------
    # Basic State Tests
    # -------------------------------------------------------------------------


    # -------------------------------------------------------------------------
    # Rule Checking Tests
    # -------------------------------------------------------------------------


    def test_check_rules_session_rule_match(self, handler):
        """Should return matching session rule."""
        # Add a session rule
        rule = PermissionRule(
            id="rule-1",
            session_id="session-1",
            profile_id=None,
            tool_name="Bash",
            tool_pattern=None,
            decision=PermissionDecision.ALLOW
        )
        handler._session_rules["session-1"] = [rule]

        with patch("app.db.database.get_permission_rules", return_value=[]):
            result = handler._check_rules("session-1", "profile-1", "Bash", {"command": "ls"})
            assert result is not None
            assert result.id == "rule-1"
            assert result.decision == PermissionDecision.ALLOW


    def test_check_rules_honours_a_rule_saved_under_the_bridge_spelling(self, handler):
        """An Allow saved from an older Antigravity card (bridge spelling)
        still decides the registry-named call; a rule on the registry name
        comes first, and an unrelated tool is not matched."""
        legacy = PermissionRule(
            id="legacy", session_id=None, profile_id="profile-1",
            tool_name="mcp__fluid_bundled__mcp__builtins__Monitor",
            tool_pattern=None, decision=PermissionDecision.ALLOW,
        )
        rows = [{
            "id": legacy.id, "profile_id": legacy.profile_id, "tool_name": legacy.tool_name,
            "tool_pattern": None, "decision": "allow",
        }]
        with patch("app.db.database.get_permission_rules", return_value=rows):
            hit = handler._check_rules("session-1", "profile-1", "mcp__builtins__Monitor", {})
            assert hit is not None and hit.id == "legacy"
            assert handler._check_rules("session-1", "profile-1", "mcp__builtins__Task", {}) is None

            handler._session_rules["session-1"] = [PermissionRule(
                id="direct", session_id="session-1", profile_id=None,
                tool_name="mcp__builtins__Monitor", tool_pattern=None,
                decision=PermissionDecision.DENY,
            )]
            hit = handler._check_rules("session-1", "profile-1", "mcp__builtins__Monitor", {})
            assert hit is not None and hit.id == "direct"

    def test_check_rules_profile_rule_match(self, handler):
        """Should return matching profile rule from database."""
        db_rule = {
            "id": "db-rule-1",
            "profile_id": "profile-1",
            "tool_name": "Bash",
            "tool_pattern": None,
            "decision": "allow"
        }

        with patch("app.db.database.get_permission_rules", return_value=[db_rule]):
            result = handler._check_rules("session-1", "profile-1", "Bash", {"command": "ls"})
            assert result is not None
            assert result.id == "db-rule-1"
            assert result.decision == PermissionDecision.ALLOW

    def test_check_rules_session_takes_precedence(self, handler):
        """Session rules should take precedence over profile rules."""
        # Add session rule (DENY)
        session_rule = PermissionRule(
            id="session-rule-1",
            session_id="session-1",
            profile_id=None,
            tool_name="Bash",
            tool_pattern=None,
            decision=PermissionDecision.DENY
        )
        handler._session_rules["session-1"] = [session_rule]

        # Profile rule (ALLOW) in database
        db_rule = {
            "id": "db-rule-1",
            "profile_id": "profile-1",
            "tool_name": "Bash",
            "tool_pattern": None,
            "decision": "allow"
        }

        with patch("app.db.database.get_permission_rules", return_value=[db_rule]):
            result = handler._check_rules("session-1", "profile-1", "Bash", {"command": "ls"})
            # Session rule (DENY) should win
            assert result is not None
            assert result.id == "session-rule-1"
            assert result.decision == PermissionDecision.DENY

    def test_a_pattern_rule_reads_a_null_path_as_no_path(self):
        """A model may send ``path: null`` for "here"; that is no lookup failure."""
        for tool in ("Grep", "Glob"):
            rule = PermissionRule(
                id="r", session_id=None, profile_id="p", tool_name=tool,
                tool_pattern="/secret/*", decision=PermissionDecision.DENY)
            assert rule.matches(tool, {"pattern": "x", "path": None}) is False

    def test_sessions_denying_names_only_the_chats_whose_deny_covers_the_call(self):
        handler = PermissionHandler()
        for session_id, tool, pattern, decision in (
            ("bash", "Bash", None, "deny"), ("bridged", "mcp__fluid_bundled__Bash", None, "deny"),
            ("git", "Bash", "git *", "deny"), ("allowed", "Bash", None, "allow"),
            ("other", "Write", None, "deny"),
        ):
            handler._add_session_rule_idempotent(session_id, tool, pattern, decision)
        assert handler.sessions_denying("Bash", {"command": "ls"}) == {"bash", "bridged"}
        assert handler.sessions_denying("Bash", {"command": "git push"}) == {"bash", "bridged", "git"}

    @pytest.mark.parametrize("in_session", [True, False], ids=["chat-allow", "newer-agent-allow"])
    def test_check_rules_a_deny_beats_every_matching_allow(self, handler, in_session):
        """An agent's Deny holds against an Allow for the chat or a newer one."""
        allow = {"id": "allow", "profile_id": "profile-1", "tool_name": "Bash",
                 "tool_pattern": None, "decision": "allow"}
        deny = {**allow, "id": "deny", "tool_pattern": "rm *", "decision": "deny"}
        if in_session:
            handler._session_rules["session-1"] = [PermissionRule(
                id="allow", session_id="session-1", profile_id=None, tool_name="Bash",
                tool_pattern=None, decision=PermissionDecision.ALLOW,
            )]
        rows = [deny] if in_session else [allow, deny]
        with patch("app.db.database.get_permission_rules", return_value=rows):
            assert handler._check_rules("session-1", "profile-1", "Bash", {"command": "rm x"}).id == "deny"
            assert handler._check_rules("session-1", "profile-1", "Bash", {"command": "ls"}).id == "allow"

    # -------------------------------------------------------------------------
    # Request Permission Tests
    # -------------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_request_permission_auto_allowed_by_rule(self, handler, mock_broadcast):
        """Should auto-allow when matching ALLOW rule exists."""
        # Add allow rule
        rule = PermissionRule(
            id="rule-1",
            session_id="session-1",
            profile_id=None,
            tool_name="Bash",
            tool_pattern=None,
            decision=PermissionDecision.ALLOW
        )
        handler._session_rules["session-1"] = [rule]

        with patch("app.db.database.get_permission_rules", return_value=[]):
            result = await handler.request_permission(
                request_id="req-1",
                session_id="session-1",
                profile_id="profile-1",
                tool_name="Bash",
                tool_input={"command": "ls"},
                broadcast_func=mock_broadcast
            )

        # Should be allowed, no broadcast (no queue)
        assert result.behavior == "allow"
        mock_broadcast.assert_not_called()

    @pytest.mark.asyncio
    async def test_request_permission_auto_denied_by_rule(self, handler, mock_broadcast):
        """Should auto-deny when matching DENY rule exists."""
        # Add deny rule
        rule = PermissionRule(
            id="rule-1",
            session_id="session-1",
            profile_id=None,
            tool_name="Bash",
            tool_pattern=None,
            decision=PermissionDecision.DENY
        )
        handler._session_rules["session-1"] = [rule]

        with patch("app.db.database.get_permission_rules", return_value=[]):
            result = await handler.request_permission(
                request_id="req-1",
                session_id="session-1",
                profile_id="profile-1",
                tool_name="Bash",
                tool_input={"command": "ls"},
                broadcast_func=mock_broadcast
            )

        # Should be denied
        assert result.behavior == "deny"
        assert "Denied by saved rule" in result.message
        mock_broadcast.assert_not_called()

    @pytest.mark.asyncio
    async def test_skip_saved_rules_puts_the_call_to_a_person(self, handler, mock_broadcast):
        """A matching ALLOW rule does not answer a call that must be asked."""
        handler._session_rules["session-1"] = [PermissionRule(
            id="rule-1",
            session_id="session-1",
            profile_id=None,
            tool_name="mcp__computer-use__request_access",
            tool_pattern=None,
            decision=PermissionDecision.ALLOW,
        )]
        with patch("app.db.database.get_permission_rules", return_value=[]):
            task = asyncio.create_task(handler.request_permission(
                request_id="req-1",
                session_id="session-1",
                profile_id="profile-1",
                tool_name="mcp__computer-use__request_access",
                tool_input={"apps": ["Notepad"]},
                broadcast_func=mock_broadcast,
                skip_saved_rules=True,
            ))
            await _wait_until(lambda: mock_broadcast.called)
            assert handler.get_queue_count("session-1") == 1
            await handler.cancel_request("req-1", "session-1")
            await task

    @pytest.mark.asyncio
    async def test_request_permission_queued(self, handler, mock_broadcast):
        """Should queue request when no rule matches and broadcast."""
        with patch("app.db.database.get_permission_rules", return_value=[]):
            # Start the request but don't wait (will timeout immediately if we await)
            task = asyncio.create_task(
                handler.request_permission(
                    request_id="req-1",
                    session_id="session-1",
                    profile_id="profile-1",
                    tool_name="Bash",
                    tool_input={"command": "rm -rf /"},
                    broadcast_func=mock_broadcast
                )
            )

            # Wait for the request to be queued and broadcast.
            await _wait_until(lambda: mock_broadcast.called)

            # Check it was queued
            assert handler.get_queue_count("session-1") == 1
            assert mock_broadcast.called

            # Verify broadcast content
            call_args = mock_broadcast.call_args[0][0]
            assert call_args["type"] == "permission_request"
            assert call_args["session_id"] == "session-1"
            assert call_args["request_id"] == "req-1"
            assert call_args["tool_name"] == "Bash"

            # Properly cancel by setting the response and signaling the event
            # This avoids the "coroutine was never awaited" warning
            await handler.cancel_request("req-1", "session-1")
            await task

    # NOTE: test_request_permission_timeout used to patch asyncio.wait_for with
    # side_effect=asyncio.TimeoutError to force an immediate top-level timeout.
    # Under the V2-only collapsed handler (#603), request_permission blocks via
    # interaction_wait.await_interaction, which calls asyncio.wait_for internally
    # inside its own polling loop and catches TimeoutError as a normal poll-miss
    # (it just loops again) — so patching asyncio.wait_for globally no longer
    # produces a fast timeout, it makes the poll loop busy-spin for the real
    # PERMISSION_TTL_SECONDS (300s) instead. Empirically confirmed to hang past
    # 20s (killed via `timeout 20`), so removed as a hang-risk rather than kept.
    # A real TTL-driven timeout would need a dedicated short-TTL integration
    # test, out of scope for this flag-removal change.

    @pytest.mark.asyncio
    async def test_request_permission_response_allow(self, handler, mock_broadcast):
        """Should return allow result when user allows."""
        with patch("app.db.database.get_permission_rules", return_value=[]):
            async def respond_after_delay():
                # Answer once the durable row exists: an answer that arrives
                # first finds nothing and the request waits out its full TTL.
                await _wait_until(lambda: handler.get_queue_count("session-1") == 1)
                await handler.respond(
                    request_id="req-1",
                    session_id="session-1",
                    decision="allow"
                )

            task = asyncio.create_task(respond_after_delay())

            result = await handler.request_permission(
                request_id="req-1",
                session_id="session-1",
                profile_id="profile-1",
                tool_name="Bash",
                tool_input={"command": "ls"},
                broadcast_func=mock_broadcast
            )

            await task

        assert result.behavior == "allow"

    @pytest.mark.asyncio
    async def test_request_permission_response_deny(self, handler, mock_broadcast):
        """Should return deny result when user denies."""
        with patch("app.db.database.get_permission_rules", return_value=[]):
            async def respond_after_delay():
                # Answer once the durable row exists: an answer that arrives
                # first finds nothing and the request waits out its full TTL.
                await _wait_until(lambda: handler.get_queue_count("session-1") == 1)
                await handler.respond(
                    request_id="req-1",
                    session_id="session-1",
                    decision="deny"
                )

            task = asyncio.create_task(respond_after_delay())

            result = await handler.request_permission(
                request_id="req-1",
                session_id="session-1",
                profile_id="profile-1",
                tool_name="Bash",
                tool_input={"command": "rm -rf /"},
                broadcast_func=mock_broadcast
            )

            await task

        assert result.behavior == "deny"

    # -------------------------------------------------------------------------
    # Respond Tests
    # -------------------------------------------------------------------------


    # -------------------------------------------------------------------------
    # Cancel Request Tests
    # -------------------------------------------------------------------------


    # -------------------------------------------------------------------------
    # Cancel All Requests Tests
    # -------------------------------------------------------------------------


    # -------------------------------------------------------------------------
    # Session Rules Management Tests
    # -------------------------------------------------------------------------


        # No error raised


# =============================================================================
# Global Singleton Tests
# =============================================================================


# =============================================================================
# Edge Cases and Security Tests
# =============================================================================


# =============================================================================
# Slice D — ToolPermissionContext enrichment field tests (D.5)
# =============================================================================

class TestEnrichmentFields:
    """
    D.5 — Verify that the 5 SDK 0.1.81 ToolPermissionContext enrichment fields
    (title, display_name, description, decision_reason, blocked_path) are
    stored on PermissionRequest, included in broadcast payloads when non-None,
    and omitted from payloads when None.
    """

    @pytest.fixture
    def handler(self):
        return PermissionHandler()

    @pytest.fixture
    def mock_broadcast(self):
        return AsyncMock()


    @pytest.mark.asyncio
    async def test_broadcast_payload_includes_enrichment_fields_when_set(self, handler, mock_broadcast):
        """Broadcast payload must include all 5 enrichment fields when non-None."""
        with patch("app.db.database.get_permission_rules", return_value=[]):
            task = asyncio.create_task(
                handler.request_permission(
                    request_id="req-enriched",
                    session_id="session-1",
                    profile_id="profile-1",
                    tool_name="Bash",
                    tool_input={"command": "rm -rf /"},
                    broadcast_func=mock_broadcast,
                    title="Dangerous command",
                    display_name="Bash",
                    description="Deletes everything",
                    decision_reason="Destructive operation detected",
                    blocked_path="/",
                )
            )

            await _wait_until(lambda: mock_broadcast.called)

            # Inspect the broadcast that was fired
            assert mock_broadcast.called
            payload = mock_broadcast.call_args[0][0]
            assert payload["type"] == "permission_request"
            assert payload["title"] == "Dangerous command"
            assert payload["display_name"] == "Bash"
            assert payload["description"] == "Deletes everything"
            assert payload["decision_reason"] == "Destructive operation detected"
            assert payload["blocked_path"] == "/"

            # Clean up
            await handler.cancel_request("req-enriched", "session-1")
            await task

    @pytest.mark.asyncio
    async def test_broadcast_payload_omits_none_enrichment_fields(self, handler, mock_broadcast):
        """Broadcast payload must NOT include enrichment fields when they are None."""
        with patch("app.db.database.get_permission_rules", return_value=[]):
            task = asyncio.create_task(
                handler.request_permission(
                    request_id="req-plain",
                    session_id="session-1",
                    profile_id="profile-1",
                    tool_name="Bash",
                    tool_input={"command": "ls"},
                    broadcast_func=mock_broadcast,
                    # enrichment fields intentionally omitted → default None
                )
            )

            await _wait_until(lambda: mock_broadcast.called)

            payload = mock_broadcast.call_args[0][0]
            assert payload["type"] == "permission_request"
            assert "title" not in payload
            assert "display_name" not in payload
            assert "description" not in payload
            assert "decision_reason" not in payload
            assert "blocked_path" not in payload

            await handler.cancel_request("req-plain", "session-1")
            await task


# =============================================================================
# Two-leg permission delivery
# =============================================================================

class TestPermissionBroadcastLegs:
    """``_broadcast_permission_request`` must deliver over BOTH legs.

    A plain prompt used to ride the origin socket alone (one bare await), while a
    redirected ProviderAgent worker prompt got the origin socket AND a user-wide
    device fan-out, each independently swallowed. That asymmetry is removed: both
    legs always run, and neither can abort the other or raise at the caller.
    """

    @pytest.fixture
    def handler(self):
        return PermissionHandler()

    @pytest.fixture
    def request_obj(self):
        return PermissionRequest(
            request_id="req-legs",
            session_id="session-legs",
            profile_id="profile-1",
            tool_name="Bash",
            tool_input={"command": "ls"},
        )

    @staticmethod
    def _session_row(api_user_id):
        return {"id": "session-legs", "api_user_id": api_user_id}

    @pytest.mark.asyncio
    async def test_fans_out_user_wide_with_resolved_user_id(self, handler, request_obj):
        """Leg 2 fires with the session owner's user id and the SAME event."""
        origin = AsyncMock()
        fanout = AsyncMock()
        from app.core import sync_engine as se

        with patch.object(se.sync_engine, "broadcast_user_permission", fanout), \
             patch("app.db.sessions.get_session", return_value=self._session_row("user-7")):
            await handler._broadcast_permission_request(request_obj, 1, origin)

        origin.assert_awaited_once()
        fanout.assert_awaited_once()
        assert fanout.await_args.args[0] == "user-7"
        # Byte-identical event down both legs (the frontend dedupes by request_id).
        assert fanout.await_args.args[1] is origin.await_args.args[0]
        assert fanout.await_args.args[1]["type"] == "permission_request"
        assert fanout.await_args.args[1]["request_id"] == "req-legs"

    @pytest.mark.asyncio
    async def test_null_api_user_maps_to_admin(self, handler, request_obj):
        """An admin-owned session has a NULL ``api_user_id``; /ws/chat registers
        those devices under the literal "admin", so the fan-out must match."""
        fanout = AsyncMock()
        from app.core import sync_engine as se

        with patch.object(se.sync_engine, "broadcast_user_permission", fanout), \
             patch("app.db.sessions.get_session", return_value=self._session_row(None)):
            await handler._broadcast_permission_request(request_obj, 1, AsyncMock())

        assert fanout.await_args.args[0] == "admin"

    @pytest.mark.asyncio
    async def test_origin_failure_does_not_block_fanout_or_raise(self, handler, request_obj):
        """The regression this fixes: a dead origin socket used to abort delivery.

        Leg 2 must still run, and the caller must never see the exception.
        """
        origin = AsyncMock(side_effect=RuntimeError("socket gone"))
        fanout = AsyncMock()
        from app.core import sync_engine as se

        with patch.object(se.sync_engine, "broadcast_user_permission", fanout), \
             patch("app.db.sessions.get_session", return_value=self._session_row("user-7")):
            await handler._broadcast_permission_request(request_obj, 1, origin)

        origin.assert_awaited_once()
        fanout.assert_awaited_once()
        assert fanout.await_args.args[0] == "user-7"


    @pytest.mark.asyncio
    async def test_unresolvable_session_skips_fanout(self, handler, request_obj):
        """No row (or a blown-up lookup) → leg 2 is skipped, leg 1 still runs."""
        origin = AsyncMock()
        fanout = AsyncMock()
        from app.core import sync_engine as se

        with patch.object(se.sync_engine, "broadcast_user_permission", fanout), \
             patch("app.db.sessions.get_session", side_effect=RuntimeError("db down")):
            await handler._broadcast_permission_request(request_obj, 1, origin)

        origin.assert_awaited_once()
        fanout.assert_not_awaited()

        origin2 = AsyncMock()
        fanout.reset_mock()
        with patch.object(se.sync_engine, "broadcast_user_permission", fanout), \
             patch("app.db.sessions.get_session", return_value=None):
            await handler._broadcast_permission_request(request_obj, 1, origin2)

        origin2.assert_awaited_once()
        fanout.assert_not_awaited()


class TestConnectorFunnelHook:
    """``request_permission`` must fan the prompt out to connector platforms.

    The funnel is best-effort: a connector-less session, a dead lookup, or a
    platform error must never break the durable permission flow itself.
    """

    @pytest.fixture
    def handler(self):
        return PermissionHandler()

    @pytest.mark.asyncio
    async def test_funnel_invoked_with_request_details(self, handler, mock_broadcast=None):

        broadcast = AsyncMock()
        captured = {}

        async def fake_deliver(**kwargs):
            captured.update(kwargs)

        with patch("app.db.database.get_permission_rules", return_value=[]), \
             patch("app.core.connector_permissions.deliver_permission_prompt", fake_deliver):
            task = asyncio.create_task(
                handler.request_permission(
                    request_id="req-funnel",
                    session_id="session-1",
                    profile_id="profile-1",
                    tool_name="Bash",
                    tool_input={"command": "rm -rf /"},
                    broadcast_func=broadcast,
                )
            )
            await _wait_until(lambda: bool(captured))
            await handler.cancel_request("req-funnel", "session-1")
            await task

        assert captured["session_id"] == "session-1"
        assert captured["request_id"] == "req-funnel"
        assert captured["tool_name"] == "Bash"
        assert captured["tool_input"] == {"command": "rm -rf /"}

    @pytest.mark.asyncio
    async def test_funnel_failure_does_not_break_request(self, handler):
        """A connector-side explosion must leave the durable flow intact."""
        broadcast = AsyncMock()

        raised = []

        async def boom(**kwargs):
            raised.append(kwargs["request_id"])
            raise RuntimeError("discord down")

        with patch("app.db.database.get_permission_rules", return_value=[]), \
             patch("app.core.connector_permissions.deliver_permission_prompt", boom):
            task = asyncio.create_task(
                handler.request_permission(
                    request_id="req-funnel2",
                    session_id="session-1",
                    profile_id="profile-1",
                    tool_name="Bash",
                    tool_input={"command": "ls"},
                    broadcast_func=broadcast,
                )
            )
            await _wait_until(lambda: bool(raised))

            # The durable row exists and the WS broadcast still happened.
            assert handler.get_queue_count("session-1") == 1
            assert broadcast.called

            await handler.cancel_request("req-funnel2", "session-1")
            await task

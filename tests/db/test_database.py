"""
Comprehensive unit tests for app/db/database.py.

Tests cover:
- Database connection and context management
- Admin operations (CRUD)
- Profile operations (CRUD, builtin flags)
- Project operations (CRUD)
- Session operations (CRUD, favorites, forks, tags)
- Session message operations (add, delete, search)
- API user operations (CRUD, credentials, GitHub config)
- Auth session operations (create, validate, cleanup)
- Usage logging and statistics
- Checkpoint operations
- User preferences
- Subagent operations
- Permission rules
- System settings
- Tag operations
- Template operations
- Webhook operations
- Rate limit operations
- Knowledge base operations
- Git repository and worktree operations
- Agent run, task, and log operations
- Analytics operations
- Audit logging
- Login attempts and lockout
- Sync log operations
"""

import logging
import pytest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app.db import database as db


# =============================================================================
# Fixtures
# =============================================================================

@pytest.fixture
def setup_profile(mock_db):
    """Create a test profile for use in tests that require foreign key references."""
    profile = db.create_profile(
        "test-profile", "Test Profile", "A test profile",
        {"model": "claude-3"}, False, []
    )
    return profile["id"]


@pytest.fixture
def setup_project(mock_db):
    """Create a test project for use in tests that require foreign key references."""
    project = db.create_project(
        "test-project", "Test Project", "A test project",
        "/path/to/project", {}
    )
    return project["id"]


@pytest.fixture
def setup_api_user(mock_db):
    """Insert a test API user directly into the database."""
    now = datetime.now(timezone.utc).isoformat()
    mock_db.execute(
        """INSERT INTO api_users (id, name, api_key_hash, is_active, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        ("user-1", "Test", "hash", True, now, now)
    )
    mock_db.commit()
    return "user-1"


# =============================================================================
# Helper Functions Tests
# =============================================================================


# =============================================================================
# Admin Operations Tests
# =============================================================================

class TestAdminOperations:
    """Test admin-related database operations."""

    def test_is_setup_required_true_when_no_admin(self, mock_db):
        """is_setup_required should return True when no admin exists."""
        assert db.is_setup_required() is True

    def test_is_setup_required_false_when_admin_exists(self, mock_db):
        """is_setup_required should return False when admin exists."""
        db.create_admin("admin", "hashed_password")
        assert db.is_setup_required() is False


# =============================================================================
# Profile Operations Tests
# =============================================================================

class TestProfileOperations:
    """Test profile-related database operations."""


    def test_update_profile_builtin_blocked(self, mock_db):
        """update_profile should block updates to builtin profiles."""
        db.create_profile("profile-1", "Builtin", None, {}, True)
        result = db.update_profile("profile-1", name="Changed")

        assert result is None

    def test_update_profile_builtin_allowed(self, mock_db):
        """update_profile should allow updates to builtin with allow_builtin=True."""
        db.create_profile("profile-1", "Builtin", None, {}, True)
        result = db.update_profile("profile-1", name="Changed", allow_builtin=True)

        assert result["name"] == "Changed"


# =============================================================================
# Project Operations Tests
# =============================================================================

class TestProjectOperations:
    """Test project-related database operations."""


    def test_get_projects_by_ids_matches_the_per_id_path(self, mock_db):
        """The batched reader must agree with ``get_project`` per id, on every
        field the session-list enrichment reads (name / path / link_group_id)."""
        for i in range(3):
            db.create_project(f"proj-{i}", f"P{i}", None, f"/p{i}")
        db.set_project_link_group("proj-1", "git:group")
        db.create_project("proj-other", "Other", None, "/other")  # not requested

        wanted = ["proj-0", "proj-1", "proj-2"]
        batched = db.get_projects_by_ids(wanted)
        assert sorted(batched) == wanted
        for pid in wanted:
            single = db.get_project(pid)
            for field in ("id", "name", "path", "link_group_id"):
                assert batched[pid][field] == single[field], (pid, field)

    def test_get_projects_by_ids_omits_missing_ids(self, mock_db):
        """A missing id is simply absent — same as ``get_project`` returning
        None — never a placeholder row."""
        db.create_project("proj-0", "P0", None, "/p0")
        batched = db.get_projects_by_ids(["proj-0", "missing"])
        assert list(batched) == ["proj-0"]
        assert db.get_project("missing") is None

    def test_get_projects_by_ids_empty_input_short_circuits(self, mock_db):
        """``WHERE id IN ()`` is a Postgres syntax error — return early."""
        db.create_project("proj-0", "P0", None, "/p0")
        assert db.get_projects_by_ids([]) == {}
        assert db.get_projects_by_ids([None, ""]) == {}
        assert db.get_projects_by_ids(iter([])) == {}

    def test_get_projects_by_ids_is_not_instance_filtered(self, mock_db):
        """Deliberate: mirrors ``get_project``, not ``get_all_projects``, so a
        session owned by ANOTHER install still resolves its project name."""
        db.create_project("proj-0", "P0", None, "/p0")
        from app.db.base import get_db

        with get_db() as conn:
            conn.cursor().execute(
                "UPDATE projects SET instance_id = %s WHERE id = %s",
                ("some-other-install", "proj-0"),
            )

        assert db.get_all_projects() == []  # instance-filtered: invisible here
        assert db.get_projects_by_ids(["proj-0"])["proj-0"]["name"] == "P0"


    def test_get_projects_by_ids_fallback_survives_a_single_bad_id(self, mock_db):
        """One raising ``get_project`` must not lose the other rows."""
        from app.db import projects as projects_db

        def flaky(pid):
            if pid == "boom":
                raise RuntimeError("row read failed")
            return {"id": pid, "name": "P0"}

        with patch.object(projects_db, "get_db",
                          side_effect=RuntimeError("batch read down")), \
                patch.object(projects_db, "get_project", side_effect=flaky):
            resolved = projects_db.get_projects_by_ids(["boom", "proj-0"])
        assert list(resolved) == ["proj-0"]


# =============================================================================
# Session Operations Tests
# =============================================================================

class TestSessionOperations:
    """Test session-related database operations."""


    def test_get_sessions_with_filters(self, mock_db, setup_profile, setup_project):
        """get_sessions should filter by various criteria."""
        db.create_session("session-1", setup_profile, project_id=setup_project)
        db.create_session("session-2", setup_profile)

        result = db.get_sessions(project_id=setup_project)

        assert len(result) == 1
        assert result[0]["id"] == "session-1"


    def test_update_session_ignores_none_increments(self, mock_db, setup_profile):
        """None increments must be skipped entirely.

        A None passes `!= 0`, so the old guards emitted
        `total_cost_usd = total_cost_usd + NULL`, which NULLs the column for
        good and then fails pydantic validation on GET /sessions/cursor.
        Providers that report no cost/usage (e.g. the fluid delegated leg) hit
        this on every turn.
        """
        db.create_session("session-1", setup_profile)
        db.update_session(
            "session-1",
            cost_increment=0.25,
            tokens_in_increment=10,
            tokens_out_increment=20,
            turn_increment=1,
        )

        result = db.update_session(
            "session-1",
            cost_increment=None,
            tokens_in_increment=None,
            tokens_out_increment=None,
            turn_increment=None,
        )

        assert result["total_cost_usd"] == 0.25
        assert result["total_tokens_in"] == 10
        assert result["total_tokens_out"] == 20
        assert result["turn_count"] == 1


    def test_legacy_archive_alias_settles_and_preserves_other_statuses(self, mock_db, setup_profile):
        """Legacy flags never persist archive or overwrite a failure status."""
        db.create_session("session-1", setup_profile, is_active=True)

        result = db.set_session_active("session-1", True, archived=True)
        assert result["status"] == "active" and not result["is_active"]

        result = db.set_session_active("session-1", False, archived=False)
        assert result["status"] == "active" and not result["is_active"]

        db.update_session("session-1", status="failed")
        result = db.set_session_active("session-1", False, archived=False)
        assert result["status"] == "failed"


    def test_clear_session_conversation(self, mock_db, setup_profile):
        """clear_session_conversation wipes transcript + message rows + usage
        counters and unlinks sdk_session_id, but KEEPS the session row — the
        in-place "Clear session" reset. Returns the old sdk_session_id.

        The v2 event log (``session_events`` + its seq counter) must go too:
        the SSE feed replays it from seq 0 as the transcript authority, so
        rows left behind resurrect the "cleared" conversation on every fresh
        hydration regardless of the other wipes."""
        from app.db import session_events as se

        db.create_session("session-1", setup_profile)
        # Link an SDK session and rack up usage / chat history / transcript rows.
        db.update_session(
            "session-1", sdk_session_id="sdk-1",
            cost_increment=0.5, tokens_in_increment=100,
            tokens_out_increment=200, turn_increment=3,
        )
        db.add_session_message("session-1", "user", "hello")
        db.add_session_message("session-1", "assistant", "hi there")
        # …and a v2 event log with its seq counter.
        se.append_events("session-1", [
            {"type": "turn.started"},
            {"type": "assistant.text_delta", "payload": {"text": "hi there"}},
            {"type": "turn.completed"},
        ])
        assert se.get_max_seq("session-1") == 3
        mock_db.execute(
            "INSERT INTO session_store_entries (project_key, session_id, subpath, entry) "
            "VALUES (?, ?, ?, ?)",
            ("proj", "sdk-1", None, '{"role":"user"}'),
        )
        mock_db.execute(
            "INSERT INTO session_store_summaries (project_key, session_id, data, mtime_ms) "
            "VALUES (?, ?, ?, ?)",
            ("proj", "sdk-1", "{}", 1),
        )
        mock_db.commit()

        prev_sdk = db.clear_session_conversation("session-1")

        # Returned the old SDK id (so the caller can clean its JSONL/subprocess).
        assert prev_sdk == "sdk-1"
        # Session row SURVIVES, unlinked and zeroed.
        s = db.get_session("session-1")
        assert s is not None
        assert s["sdk_session_id"] is None
        assert s["total_cost_usd"] == 0
        assert s["total_tokens_in"] == 0
        assert s["total_tokens_out"] == 0
        assert s["turn_count"] == 0
        # Chat history + SDK transcript mirror wiped.
        assert db.get_session_messages("session-1") == []
        cur = mock_db.execute(
            "SELECT COUNT(*) FROM session_store_entries WHERE session_id = ?", ("sdk-1",)
        )
        assert cur.fetchone()[0] == 0
        cur = mock_db.execute(
            "SELECT COUNT(*) FROM session_store_summaries WHERE session_id = ?", ("sdk-1",)
        )
        assert cur.fetchone()[0] == 0
        # v2 event log wiped WITH its counter row.
        cur = mock_db.execute(
            "SELECT COUNT(*) FROM session_events WHERE session_id = ?", ("session-1",)
        )
        assert cur.fetchone()[0] == 0
        cur = mock_db.execute(
            "SELECT COUNT(*) FROM session_event_counters WHERE session_id = ?",
            ("session-1",),
        )
        assert cur.fetchone()[0] == 0
        # The counter reset puts the session in a brand-new session's state:
        # max_seq reads 0 and the next conversation allocates from seq 1.
        assert se.get_max_seq("session-1") == 0
        assert se.append_events("session-1", [{"type": "turn.started"}]) == (1, 1)


# =============================================================================
# Session Message Operations Tests
# =============================================================================

class TestSessionMessageOperations:
    """Test session message operations."""


    def test_get_session_messages(self, mock_db, setup_profile):
        """get_session_messages should return all messages for session."""
        db.create_session("session-1", setup_profile)
        db.add_session_message("session-1", "user", "First")
        db.add_session_message("session-1", "assistant", "Second")

        result = db.get_session_messages("session-1")

        assert len(result) == 2
        assert result[0]["content"] == "First"
        assert result[1]["content"] == "Second"


def _captured_search_ctes(queries: list[str], expected: int) -> list[str]:
    """Separate schema discovery from search SQL without ignoring unknown queries."""
    searches = []
    for sql in queries:
        if sql.startswith("SELECT column_name FROM information_schema.columns "):
            assert "table_schema = 'public'" in sql
            assert "table_name = %s AND column_name = %s" in sql
            continue
        if sql.startswith("SELECT table_name FROM information_schema.tables "):
            assert "table_schema = 'public' AND table_name = %s" in sql
            continue
        if sql == "SELECT set_config('jit', 'off', true) AS jit":
            continue
        assert sql.lstrip().startswith("WITH title_matches AS ("), sql
        searches.append(sql)
    assert len(searches) == expected
    return searches


class TestSearchSessionsSql:
    """Always-on structural guard for the Postgres-native search SQL.

    The FTS behavior itself can't run under the sqlite shim (it is exercised
    against real Postgres in tests/db/test_universal_search_pg.py), but the query's most fragile property is mechanical: the
    title_matches and content_matches CTEs feed ``SELECT * ... UNION ALL``,
    which silently mispairs values — or errors at runtime on Postgres only —
    the moment one CTE's column list drifts from the other (how a per-CTE
    column like is_active can be missed). Capture the SQL without a database
    and assert the
    two column lists stay symmetric.
    """

    @staticmethod
    def _split_top_level(cols: str) -> list:
        """Split a column list on commas, ignoring commas inside parens
        (ts_headline's arguments and options string contain both)."""
        parts, depth, buf = [], 0, []
        for ch in cols:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            if ch == "," and depth == 0:
                parts.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
        tail = "".join(buf).strip()
        if tail:
            parts.append(tail)
        return parts

    @staticmethod
    def _output_name(col: str) -> str:
        """The name a column contributes to the CTE's output row: its alias
        when present, else the bare name after the table qualifier."""
        lowered = col.lower()
        if " as " in lowered:
            return col[lowered.rindex(" as ") + 4:].strip()
        return col.rsplit(".", 1)[-1].strip()

    def _captured_search_sql(self) -> str:
        from unittest.mock import MagicMock

        captured = []
        cursor = MagicMock()
        cursor.fetchall.return_value = []
        cursor.fetchone.return_value = None  # Pre-upgrade schema discovery.
        cursor.execute.side_effect = lambda sql, params=None: captured.append(sql)

        with patch("app.db.sessions.get_db"), \
             patch("app.db.sessions.get_cursor", return_value=cursor):
            from app.db import sessions as db_sessions
            db_sessions.search_sessions("react hooks")

        return _captured_search_ctes(captured, expected=1)[0]


    def test_every_cte_keeps_history_but_excludes_failed(self):
        """All four CTEs (title / legacy / SDK / native content) drop
        ``status IN ('archived','failed')``. ``'failed'`` is ProviderAgent's
        verdict on a worker session whose dispatch errored: the transcript stays
        reachable from the session LISTS (visibility is deliberately unchanged),
        but a dead worker must not compete with real conversations for search
        hits. A new turn on such a session revives it to ``'active'`` and it
        becomes searchable again."""
        sql = self._captured_search_sql()

        assert sql.count("COALESCE(s.status, 'active') <> 'failed'") == 4
        assert "s.status != 'archived'" not in sql


    def test_scoping_predicates_preserved(self):
        """API-user / project scoping must survive the CTE rework: with filters
        supplied, the outer WHERE still appends the scoping predicates and the
        per-install isolation clause is threaded through each CTE unchanged."""
        from unittest.mock import MagicMock

        captured = []
        cursor = MagicMock()
        cursor.fetchall.return_value = []
        cursor.execute.side_effect = lambda sql, params=None: captured.append((sql, params))
        cursor.fetchone.return_value = None  # Projection is not installed in this SQL double.

        with patch("app.db.sessions.get_db"), \
             patch("app.db.sessions.get_cursor", return_value=cursor):
            from app.db import sessions as db_sessions
            db_sessions.search_sessions(
                "react hooks", project_id="p1", api_user_id="u1"
            )

        sql = _captured_search_ctes([query for query, _ in captured], expected=1)[0]
        params = next(params for query, params in captured if query == sql)
        assert "AND project_id = %s" in sql
        assert "AND api_user_id = %s" in sql
        # Trailing filter params appended after the CTE params in order.
        assert params[-3:] == ["p1", "u1", 20]


# =============================================================================
# Auth Session Operations Tests
# =============================================================================

class TestAuthSessionOperations:
    """Test auth session operations."""


    def test_legacy_auth_session_never_grants_access(self, mock_db):
        """Even an unexpired row from the old password flow stays retired."""
        expires = datetime.now(timezone.utc) + timedelta(hours=24)
        db.create_auth_session("token123", expires)

        result = db.get_auth_session("token123")

        assert result is None

    def test_get_auth_session_expired(self, mock_db):
        """get_auth_session should not return expired session."""
        expires = datetime.now(timezone.utc) - timedelta(hours=1)
        db.create_auth_session("token123", expires)

        result = db.get_auth_session("token123")

        assert result is None

    def test_delete_auth_session(self, mock_db):
        """delete_auth_session should delete session."""
        expires = datetime.now(timezone.utc) + timedelta(hours=24)
        db.create_auth_session("token123", expires)
        db.delete_auth_session("token123")

        assert db.get_auth_session("token123") is None


# =============================================================================
# System Settings Operations Tests
# =============================================================================


# =============================================================================
# Tag Operations Tests
# =============================================================================


# =============================================================================
# Session Tag Operations Tests
# =============================================================================


# =============================================================================
# Subagent Operations Tests
# =============================================================================


# =============================================================================
# Template Operations Tests
# =============================================================================


# =============================================================================
# Clear All Sessions Test
# =============================================================================

class TestClearAllSessions:
    """Test clearing all sessions."""

    def test_clear_all_sessions(self, mock_db, setup_api_user):
        """clear_all_sessions should delete all auth and API key sessions."""
        # Create some auth sessions
        expires = datetime.now(timezone.utc) + timedelta(hours=24)
        db.create_auth_session("auth-token-1", expires)
        db.create_auth_session("auth-token-2", expires)

        # Create API key session directly
        mock_db.execute(
            "INSERT INTO api_key_sessions (token, api_user_id, expires_at) VALUES (?, ?, ?)",
            ("api-token-1", "user-1", expires.isoformat())
        )
        mock_db.commit()

        admin_count, api_count = db.clear_all_sessions()

        assert admin_count == 2
        assert api_count == 1


# =============================================================================
# Usage Logging Tests
# =============================================================================

class TestUsageLogging:
    """Test usage logging operations."""


    def test_get_usage_stats(self, mock_db, setup_profile):
        """get_usage_stats should return aggregated stats."""
        db.create_session("session-1", setup_profile)
        db.log_usage("session-1", setup_profile, "model", 50, 100, 0.01, 500)
        db.log_usage("session-1", setup_profile, "model", 50, 100, 0.02, 500)

        stats = db.get_usage_stats()

        assert stats["total_queries"] == 2
        assert stats["total_tokens_in"] == 100
        assert stats["total_tokens_out"] == 200
        assert stats["total_cost_usd"] == 0.03


    def test_get_all_session_usage_multiple_turns(self, mock_db, setup_profile):
        """get_all_session_usage should return all entries with cumulative costs."""
        db.create_session("session-1", setup_profile)
        db.log_usage("session-1", setup_profile, "model-1", 50, 100, 0.01, 500)
        db.log_usage("session-1", setup_profile, "model-1", 75, 150, 0.02, 750)
        db.log_usage("session-1", setup_profile, "model-1", 100, 200, 0.03, 1000)

        result = db.get_all_session_usage("session-1")

        assert len(result) == 3
        # First turn
        assert result[0]["cost_usd"] == 0.01
        assert result[0]["cumulative_cost_usd"] == 0.01
        assert result[0]["turn_index"] == 0
        # Second turn
        assert result[1]["cost_usd"] == 0.02
        assert result[1]["cumulative_cost_usd"] == 0.03  # 0.01 + 0.02
        assert result[1]["turn_index"] == 1
        # Third turn
        assert result[2]["cost_usd"] == 0.03
        assert result[2]["cumulative_cost_usd"] == 0.06  # 0.01 + 0.02 + 0.03
        assert result[2]["turn_index"] == 2


# =============================================================================
# User Preferences Tests
# =============================================================================

class TestUserPreferences:
    """Test user preference operations."""


    def test_set_user_preference_stores_valid_json(self, mock_db):
        """set_user_preference should store a JSON-encoded value, not a bare string."""
        db.set_user_preference("admin", "Admin", "timezone", "America/New_York")

        cursor = mock_db.execute(
            "SELECT value FROM user_preferences "
            "WHERE user_type = ? AND user_id = ? AND key = ?",
            ("admin", "Admin", "timezone"),
        )
        raw = cursor.fetchone()[0]
        # Stored form must be valid JSON (a quoted string), so the read path
        # round-trips cleanly without hitting the legacy fallback.
        assert raw == '"America/New_York"'
        import json as _json
        assert _json.loads(raw) == "America/New_York"

    def _insert_legacy_bare_string_pref(self, mock_db, user_type, user_id, key, value):
        """Insert a legacy bare-string preference (pre-JSON-encoding) directly."""
        now = datetime.now(timezone.utc).isoformat()
        mock_db.execute(
            """INSERT INTO user_preferences (user_type, user_id, key, value, updated_at)
               VALUES (?, ?, ?, ?, ?)""",
            (user_type, user_id, key, value, now),
        )
        mock_db.commit()

    def test_get_user_preference_legacy_bare_string(self, mock_db, caplog):
        """A legacy bare-string value should be returned as-is with no warning."""
        self._insert_legacy_bare_string_pref(
            mock_db, "admin", "Admin", "timezone", "America/New_York"
        )

        with caplog.at_level(logging.WARNING):
            result = db.get_user_preference("admin", "Admin", "timezone")

        assert result is not None
        assert result["value"] == "America/New_York"
        assert not any(
            "Invalid JSON in preference" in rec.getMessage() for rec in caplog.records
        )


# =============================================================================
# Sync Log Tests
# =============================================================================

class TestSyncLog:
    """Test sync log operations."""


    def test_get_sync_logs(self, mock_db, setup_profile):
        """get_sync_logs should return logs since given ID."""
        db.create_session("session-1", setup_profile)
        db.add_sync_log("session-1", "event1", "type1", "id1")
        log2 = db.add_sync_log("session-1", "event2", "type2", "id2")

        result = db.get_sync_logs("session-1", log2["id"] - 1)

        assert len(result) == 1
        assert result[0]["event_type"] == "event2"


# =============================================================================
# Permission Rules Tests
# =============================================================================

class TestPermissionRules:
    """Test permission rule operations."""


    def test_get_permission_rules_for_profile(self, mock_db, setup_profile):
        """get_permission_rules should return rules for profile."""
        db.add_permission_rule(setup_profile, "bash", None, "allow")
        db.add_permission_rule(setup_profile, "read", None, "allow")

        result = db.get_permission_rules(profile_id=setup_profile)

        assert len(result) == 2

    def test_delete_permission_rule(self, mock_db, setup_profile):
        """delete_permission_rule should delete rule."""
        created = db.add_permission_rule(setup_profile, "bash", None, "allow")

        result = db.delete_permission_rule(created["id"])

        assert result is True
        assert db.get_permission_rule(created["id"]) is None


# =============================================================================
# Git Repository Tests
# =============================================================================


# =============================================================================
# Worktree Tests
# =============================================================================


# =============================================================================
# Audit Log Tests
# =============================================================================

class TestAuditLog:
    """Test audit log operations."""


    def test_get_audit_logs(self, mock_db):
        """get_audit_logs should return logs."""
        db.create_audit_log("log-1", "login", user_id="user-1")
        db.create_audit_log("log-2", "logout", user_id="user-1")

        result = db.get_audit_logs(limit=10)

        assert len(result) == 2


# =============================================================================
# Credential Policies Tests
# =============================================================================

class TestCredentialPolicies:
    """Test credential policy operations."""


    def test_update_credential_policy(self, mock_db):
        """update_credential_policy should update policy."""
        mock_db.execute("""
            INSERT INTO credential_policies (id, policy, description)
            VALUES ('test_key', 'optional', 'Test')
        """)
        mock_db.commit()

        result = db.update_credential_policy("test_key", "admin_provided", "Updated")

        assert result["policy"] == "admin_provided"


# =============================================================================
# User Credential Operations Tests
# =============================================================================

class TestUserCredentials:
    """Test user credential operations."""

    def test_set_user_credential(self, mock_db, setup_api_user):
        """set_user_credential should store encrypted credential."""
        result = db.set_user_credential("user-1", "openai_api_key", "enc:encrypted_value")

        assert result["credential_type"] == "openai_api_key"
        assert result["encrypted_value"] == "enc:encrypted_value"


    def test_delete_user_credential(self, mock_db, setup_api_user):
        """delete_user_credential should delete credential."""
        db.set_user_credential("user-1", "openai_api_key", "enc:value")

        result = db.delete_user_credential("user-1", "openai_api_key")

        assert result is True
        assert db.get_user_credential("user-1", "openai_api_key") is None


# =============================================================================
# Template Categories Tests
# =============================================================================


# =============================================================================
# Subagent Builtin Tests
# =============================================================================


# =============================================================================
# Additional Session Tests
# =============================================================================

class TestSessionWorktreeRelations:
    """Test session-worktree relationship operations."""

    @pytest.fixture
    def setup_worktree(self, mock_db, setup_project):
        """Create a worktree for tests."""
        repo = db.create_git_repository("repo-1", setup_project)
        wt = db.create_worktree("wt-1", repo["id"], "main", "/path")
        return wt["id"]

    def test_get_worktree_by_session(self, mock_db, setup_profile, setup_worktree):
        """get_worktree_by_session should return worktree for session."""
        # Create session with worktree
        db.create_session("session-1", setup_profile, worktree_id=setup_worktree)

        result = db.get_worktree_by_session("session-1")

        assert result is not None
        assert result["id"] == setup_worktree

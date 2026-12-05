"""
Extended unit tests for app/db/database.py.

These tests cover additional functions to increase coverage beyond the base tests.
"""

import pytest

from app.db import database as db


@pytest.fixture
def setup_profile(mock_db):
    """Create a test profile for use in tests that require foreign key references."""
    profile = db.create_profile(
        "test-profile", "Test Profile", "A test profile",
        {"model": "claude-3"}, False, []
    )
    return profile["id"]


# =============================================================================
# User Credential Policy Tests
# =============================================================================


# =============================================================================
# Analytics Operations Tests
# =============================================================================


class TestAnalyticsOperations:
    """Test analytics operations."""


    def test_session_less_usage_counts_in_stats_and_trends(self, mock_db, setup_profile):
        """Internal generation spend has no session (usage_log.session_id NULL).
        Both the totals and the trend query LEFT JOIN sessions, so it must still
        be counted — an inner join silently dropped it from the trend chart."""
        db.log_usage(None, setup_profile, "claude-3", 100, 200, 0.10, 1000)

        stats = db.get_analytics_usage_stats()
        assert stats["total_tokens_in"] == 100
        assert stats["total_tokens_out"] == 200

        trends = db.get_analytics_usage_trends(interval="day")
        assert sum(t["query_count"] for t in trends) == 1
        assert sum(t["tokens_in"] for t in trends) == 100
        assert round(sum(t["cost_usd"] for t in trends), 6) == 0.10


# =============================================================================
# Git Repository Extended Tests
# =============================================================================


# =============================================================================
# Template Extended Tests
# =============================================================================


# =============================================================================
# Session Update Extended Tests
# =============================================================================


# =============================================================================
# Subagent Extended Tests
# =============================================================================


# =============================================================================
# Profile Extended Tests
# =============================================================================

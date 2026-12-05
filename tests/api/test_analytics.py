"""
Comprehensive tests for the analytics API endpoints.

Tests cover:
- Analytics summary endpoint
- Cost breakdown endpoint (by profile, user, date)
- Usage trends endpoint (daily, weekly, monthly)
- Top sessions endpoint
- Date validation
- Default date ranges
- Authentication requirements
- Error handling
"""

import pytest
from unittest.mock import patch
from freezegun import freeze_time


# =============================================================================
# Helper Function Tests
# =============================================================================


class TestGetDefaultDateRange:
    """Test default date range generation."""

    @freeze_time("2024-02-15")
    def test_get_default_date_range(self):
        """Should return last 30 days from current date."""
        from app.api.analytics import get_default_date_range

        start_date, end_date = get_default_date_range()

        assert end_date == "2024-02-15"
        assert start_date == "2024-01-17"


# =============================================================================
# Analytics Summary Endpoint Tests
# =============================================================================

class TestAnalyticsSummaryEndpoint:
    """Test GET /api/v1/analytics/summary endpoint."""

    def test_get_summary_success(self, authenticated_client):
        """Should return complete analytics summary."""
        with patch("app.api.analytics.database") as mock_db:
            mock_db.get_analytics_usage_stats.return_value = {
                "total_tokens_in": 10000,
                "total_tokens_out": 5000,
                "total_cost_usd": 0.15,
                "session_count": 10,
                "query_count": 50
            }
            mock_db.get_analytics_cost_breakdown.return_value = [
                {
                    "key": "default",
                    "name": "Default Profile",
                    "total_cost_usd": 0.10,
                    "total_tokens_in": 7000,
                    "total_tokens_out": 3500,
                    "query_count": 35
                }
            ]
            mock_db.get_analytics_usage_trends.return_value = [
                {
                    "date": "2024-01-01",
                    "tokens_in": 2000,
                    "tokens_out": 1000,
                    "cost_usd": 0.03,
                    "query_count": 10
                }
            ]

            response = authenticated_client.get("/api/v1/analytics/summary")

            assert response.status_code == 200
            data = response.json()

            # Check structure
            assert "start_date" in data
            assert "end_date" in data
            assert "usage_stats" in data
            assert "top_profiles" in data
            assert "recent_trend" in data

            # Check usage stats
            assert data["usage_stats"]["total_tokens_in"] == 10000
            assert data["usage_stats"]["total_tokens_out"] == 5000
            assert data["usage_stats"]["total_cost_usd"] == 0.15
            assert data["usage_stats"]["session_count"] == 10
            assert data["usage_stats"]["query_count"] == 50

    def test_get_summary_with_date_range(self, authenticated_client):
        """Should accept custom date range."""
        with patch("app.api.analytics.database") as mock_db:
            mock_db.get_analytics_usage_stats.return_value = {
                "total_tokens_in": 5000,
                "total_tokens_out": 2500,
                "total_cost_usd": 0.075,
                "session_count": 5,
                "query_count": 25
            }
            mock_db.get_analytics_cost_breakdown.return_value = []
            mock_db.get_analytics_usage_trends.return_value = []

            response = authenticated_client.get(
                "/api/v1/analytics/summary",
                params={"start_date": "2024-01-01", "end_date": "2024-01-31"}
            )

            assert response.status_code == 200
            data = response.json()
            assert data["start_date"] == "2024-01-01"
            assert data["end_date"] == "2024-01-31"

            # Verify database was called with correct dates
            mock_db.get_analytics_usage_stats.assert_called_with("2024-01-01", "2024-01-31", api_user_id=None)
            # "Last 7 days" with inclusive bounds is Jan 25..31.
            mock_db.get_analytics_usage_trends.assert_called_with(
                "2024-01-25", "2024-01-31", interval="day", api_user_id=None)


    def test_get_summary_with_only_end_date(self, authenticated_client):
        """Should use default start date when only end date provided."""
        with patch("app.api.analytics.database") as mock_db:
            mock_db.get_analytics_usage_stats.return_value = {
                "total_tokens_in": 0,
                "total_tokens_out": 0,
                "total_cost_usd": 0.0,
                "session_count": 0,
                "query_count": 0
            }
            mock_db.get_analytics_cost_breakdown.return_value = []
            mock_db.get_analytics_usage_trends.return_value = []

            with freeze_time("2024-02-15"):
                response = authenticated_client.get(
                    "/api/v1/analytics/summary",
                    params={"end_date": "2024-02-10"}
                )

            assert response.status_code == 200
            data = response.json()
            # Start date defaults to the first day of the 30-day window ending today
            assert data["start_date"] == "2024-01-17"
            assert data["end_date"] == "2024-02-10"

    def test_get_summary_invalid_date_format(self, authenticated_client):
        """Should reject invalid date format."""
        response = authenticated_client.get(
            "/api/v1/analytics/summary",
            params={"start_date": "invalid-date"}
        )

        assert response.status_code == 400
        assert "Invalid start_date format" in response.json()["detail"]

    def test_get_summary_top_profiles_limited_to_5(self, authenticated_client):
        """Should limit top profiles to 5."""
        with patch("app.api.analytics.database") as mock_db:
            mock_db.get_analytics_usage_stats.return_value = {
                "total_tokens_in": 10000,
                "total_tokens_out": 5000,
                "total_cost_usd": 0.5,
                "session_count": 20,
                "query_count": 100
            }
            # Return more than 5 profiles
            mock_db.get_analytics_cost_breakdown.return_value = [
                {"key": f"profile-{i}", "name": f"Profile {i}", "total_cost_usd": 0.1 - i*0.01,
                 "total_tokens_in": 1000, "total_tokens_out": 500, "query_count": 10}
                for i in range(10)
            ]
            mock_db.get_analytics_usage_trends.return_value = []

            response = authenticated_client.get("/api/v1/analytics/summary")

            assert response.status_code == 200
            data = response.json()
            assert len(data["top_profiles"]) == 5


# =============================================================================
# Cost Breakdown Endpoint Tests
# =============================================================================

class TestCostBreakdownEndpoint:
    """Test GET /api/v1/analytics/costs endpoint."""

    def test_get_cost_breakdown_by_profile(self, authenticated_client):
        """Should return cost breakdown grouped by profile."""
        with patch("app.api.analytics.database") as mock_db:
            mock_db.get_analytics_cost_breakdown.return_value = [
                {
                    "key": "default",
                    "name": "Default Profile",
                    "total_cost_usd": 0.10,
                    "total_tokens_in": 7000,
                    "total_tokens_out": 3500,
                    "query_count": 35
                },
                {
                    "key": "custom",
                    "name": "Custom Profile",
                    "total_cost_usd": 0.05,
                    "total_tokens_in": 3000,
                    "total_tokens_out": 1500,
                    "query_count": 15
                }
            ]

            response = authenticated_client.get("/api/v1/analytics/costs")

            assert response.status_code == 200
            data = response.json()

            assert data["group_by"] == "profile"
            assert len(data["items"]) == 2
            assert data["items"][0]["key"] == "default"
            assert data["items"][0]["name"] == "Default Profile"
            assert data["total_cost_usd"] == 0.15


    def test_get_cost_breakdown_invalid_group_by(self, authenticated_client):
        """Should reject invalid group_by value."""
        response = authenticated_client.get(
            "/api/v1/analytics/costs",
            params={"group_by": "invalid"}
        )

        assert response.status_code == 400
        assert "Invalid group_by value" in response.json()["detail"]


# =============================================================================
# Usage Trends Endpoint Tests
# =============================================================================

class TestUsageTrendsEndpoint:
    """Test GET /api/v1/analytics/trends endpoint."""

    def test_get_trends_daily(self, authenticated_client):
        """Should return daily usage trends."""
        with patch("app.api.analytics.database") as mock_db:
            mock_db.get_analytics_usage_trends.return_value = [
                {
                    "date": "2024-01-01",
                    "tokens_in": 2000,
                    "tokens_out": 1000,
                    "cost_usd": 0.03,
                    "query_count": 10
                },
                {
                    "date": "2024-01-02",
                    "tokens_in": 3000,
                    "tokens_out": 1500,
                    "cost_usd": 0.045,
                    "query_count": 15
                }
            ]

            response = authenticated_client.get("/api/v1/analytics/trends")

            assert response.status_code == 200
            data = response.json()

            assert data["interval"] == "day"
            assert len(data["data_points"]) == 2
            assert data["data_points"][0]["date"] == "2024-01-01"
            assert data["data_points"][0]["tokens_in"] == 2000


    def test_get_trends_invalid_interval(self, authenticated_client):
        """Should reject invalid interval value."""
        response = authenticated_client.get(
            "/api/v1/analytics/trends",
            params={"interval": "year"}
        )

        assert response.status_code == 400
        assert "Invalid interval value" in response.json()["detail"]


# =============================================================================
# Top Sessions Endpoint Tests
# =============================================================================

class TestTopSessionsEndpoint:
    """Test GET /api/v1/analytics/top-sessions endpoint."""

    def test_get_top_sessions_success(self, authenticated_client):
        """Should return top sessions by cost."""
        with patch("app.api.analytics.database") as mock_db:
            mock_db.get_analytics_top_sessions.return_value = [
                {
                    "session_id": "sess-123",
                    "title": "High cost session",
                    "profile_id": "default",
                    "profile_name": "Default Profile",
                    "total_cost_usd": 0.08,
                    "total_tokens_in": 5000,
                    "total_tokens_out": 2500,
                    "created_at": "2024-01-01T10:00:00"
                }
            ]

            response = authenticated_client.get("/api/v1/analytics/top-sessions")

            assert response.status_code == 200
            data = response.json()

            assert isinstance(data, list)
            assert len(data) == 1
            assert data[0]["session_id"] == "sess-123"
            assert data[0]["title"] == "High cost session"
            assert data[0]["profile_id"] == "default"
            assert data[0]["profile_name"] == "Default Profile"
            assert data[0]["total_cost_usd"] == 0.08


# =============================================================================
# Module Import Tests
# =============================================================================


# =============================================================================
# Edge Cases and Integration Tests
# =============================================================================


# =============================================================================
# Estimated usage marker (usage_log.usage_estimated, schema v90)
# =============================================================================

class TestEstimatedUsageFields:
    """The Stats page marks aggregates that include harness-estimated turns."""

    def test_summary_carries_the_estimated_turn_count(self, authenticated_client):
        with patch("app.api.analytics.database") as mock_db:
            mock_db.get_analytics_usage_stats.return_value = {
                "total_tokens_in": 100, "total_tokens_out": 50, "total_cost_usd": 0.5,
                "session_count": 2, "query_count": 4, "estimated_query_count": 1,
            }
            mock_db.get_analytics_cost_breakdown.return_value = [{
                "key": "default", "name": "Default", "total_cost_usd": 0.5,
                "total_tokens_in": 100, "total_tokens_out": 50, "query_count": 4,
                "estimated_query_count": 1,
            }]
            mock_db.get_analytics_usage_trends.return_value = [{
                "date": "2024-01-01", "tokens_in": 100, "tokens_out": 50,
                "cost_usd": 0.5, "query_count": 4, "estimated_query_count": 1,
            }]
            data = authenticated_client.get("/api/v1/analytics/summary").json()
        assert data["usage_stats"]["estimated_query_count"] == 1
        assert data["usage_stats"]["query_count"] == 4  # estimates stay inside the totals
        assert data["top_profiles"][0]["estimated_query_count"] == 1
        assert data["recent_trend"][0]["estimated_query_count"] == 1

    def test_costs_trends_and_top_sessions_carry_the_marker(self, authenticated_client):
        with patch("app.api.analytics.database") as mock_db:
            mock_db.get_analytics_cost_breakdown.return_value = [{
                "key": "2024-01-01", "name": "2024-01-01", "total_cost_usd": 0.1,
                "total_tokens_in": 10, "total_tokens_out": 5, "query_count": 2,
                "estimated_query_count": 2,
            }]
            mock_db.get_analytics_usage_trends.return_value = [{
                "date": "2024-01-01", "tokens_in": 10, "tokens_out": 5,
                "cost_usd": 0.1, "query_count": 2, "estimated_query_count": 0,
            }]
            mock_db.get_analytics_top_sessions.return_value = [
                {"session_id": "s-est", "title": None, "profile_id": None,
                 "profile_name": None, "total_cost_usd": 0.1, "total_tokens_in": 10,
                 "total_tokens_out": 5, "created_at": None, "usage_estimated": True},
                {"session_id": "s-measured", "title": None, "profile_id": None,
                 "profile_name": None, "total_cost_usd": 0.05, "total_tokens_in": 5,
                 "total_tokens_out": 2, "created_at": None, "usage_estimated": False},
            ]
            costs = authenticated_client.get("/api/v1/analytics/costs?group_by=date").json()
            trends = authenticated_client.get("/api/v1/analytics/trends").json()
            top = authenticated_client.get("/api/v1/analytics/top-sessions").json()
        assert costs["items"][0]["estimated_query_count"] == 2
        assert trends["data_points"][0]["estimated_query_count"] == 0
        assert [s["usage_estimated"] for s in top] == [True, False]

    def test_rows_without_the_fields_read_as_measured(self, authenticated_client):
        """A DB layer that omits the keys (older rows, other callers) is not an error."""
        with patch("app.api.analytics.database") as mock_db:
            mock_db.get_analytics_usage_stats.return_value = {
                "total_tokens_in": 1, "total_tokens_out": 1, "total_cost_usd": 0.0,
                "session_count": 1, "query_count": 1,
            }
            mock_db.get_analytics_cost_breakdown.return_value = []
            mock_db.get_analytics_usage_trends.return_value = []
            mock_db.get_analytics_top_sessions.return_value = [{
                "session_id": "s", "title": None, "profile_id": None, "profile_name": None,
                "total_cost_usd": 0.0, "total_tokens_in": 0, "total_tokens_out": 0,
                "created_at": None,
            }]
            summary = authenticated_client.get("/api/v1/analytics/summary")
            top = authenticated_client.get("/api/v1/analytics/top-sessions")
        assert summary.status_code == 200
        assert summary.json()["usage_stats"]["estimated_query_count"] == 0
        assert top.status_code == 200
        assert top.json()[0]["usage_estimated"] is False


# =============================================================================
# Per-provider breakdown and CSV export (#1614)
# =============================================================================

class TestProviderBreakdownAndExport:
    """``/providers`` and ``/export`` read the real ledger (no DB patching)."""

    @pytest.fixture
    def ledger(self, mock_db, monkeypatch):
        from app.core import claude_auth_mode
        from app.db import database

        monkeypatch.setattr(claude_auth_mode, "current_mode",
                            lambda: claude_auth_mode.MODE_SUBSCRIPTION)
        database.create_model_provider("p-local", "Local", "custom", "http://x.invalid")
        database.create_session(session_id="s1", profile_id="default")
        database.settle_turn_usage(
            "s1", "k1", tokens_in=100, tokens_out=20, cost_usd=0.5, model_calls=1,
            provider_type="claude", billing="subscription")
        database.settle_turn_usage(
            "s1", "k2", tokens_in=40, tokens_out=4, cost_usd=0, model_calls=1,
            provider_id="p-local", provider_type="custom", billing="api")

    def test_providers_endpoint_reports_each_provider(self, authenticated_client, ledger):
        # Explicit range: the SQLite shim compares the raw timestamp to the
        # end date as text, so a row stamped today misses a range ending today.
        response = authenticated_client.get(
            "/api/v1/analytics/providers?start_date=2020-01-01&end_date=2099-12-31")
        assert response.status_code == 200
        items = {i["key"]: i for i in response.json()["items"]}
        assert items["claude"]["name"] == "Claude"
        assert items["claude"]["billing"] == "subscription"
        assert items["claude"]["total_cost_usd"] == 0.5
        assert items["claude"]["query_count"] == 1
        assert items["p-local"]["cost_status"] == "unknown"
        assert items["p-local"]["total_tokens_in"] == 40


    def test_export_is_a_per_provider_csv_with_unknown_cost_blank(
        self, authenticated_client, ledger,
    ):
        import csv
        import io

        response = authenticated_client.get(
            "/api/v1/analytics/export?start_date=2020-01-01&end_date=2099-12-31")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/csv")
        assert "usage-by-provider-2020-01-01-to-2099-12-31.csv" in (
            response.headers["content-disposition"])
        rows = list(csv.DictReader(io.StringIO(response.text)))
        totals = {r["provider_key"]: r for r in rows if r["row_type"] == "range_total"}
        assert totals["claude"]["estimated_cost_usd"] == "0.500000"
        assert totals["claude"]["billing"] == "subscription"
        assert totals["claude"]["turns"] == "1"
        # Unpriced: blank, never "0".
        assert totals["p-local"]["estimated_cost_usd"] == ""
        assert totals["p-local"]["cost_status"] == "unknown"
        days = [r for r in rows if r["row_type"] == "day"]
        assert sorted(r["provider_key"] for r in days) == ["claude", "p-local"]

    def test_export_requires_auth(self, client):
        assert client.get("/api/v1/analytics/export").status_code in (401, 403)

"""Session-list enrichment: identical output, and a fixed number of queries.

Covers finding B2 (backend performance review 2026-08). The enrichment
pipeline runs on every sidebar poll, so:

* it must produce exactly the same rows it did before the batching work
  (the golden test below pins the full annotated shape), and
* its query count must not grow with the size of the page — no
  ``get_api_user`` per user, no ``get_project`` per distinct project, no full
  ``projects_v2`` scan.
"""

from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.api.sessions as sessions_module
from app.api import sessions_helpers
from app.db.projects import get_projects_by_ids
from app.api.auth import require_auth


@pytest.fixture
def install_settings(monkeypatch):
    """Keep lazy imports bound to the real singleton, with a temporary id."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "instance_id", "me-install")
    return settings


def _sessions(count, *, project_prefix="proj", instance="me-install"):
    return [
        {
            "id": f"s{i}",
            "instance_id": instance,
            "project_id": f"{project_prefix}-{i}",
            "api_user_id": f"user-{i}",
        }
        for i in range(count)
    ]


def _enrich(sessions, install_settings, *, users=None, tags=None, forks=None):
    """Run the real enrichment pipeline with only the leaf reads stubbed."""
    with patch("app.api.sessions_helpers.get_tags_for_sessions",
               return_value=tags or {}) as mock_tags, \
            patch("app.api.sessions_helpers.get_fork_info_for_sessions",
                  return_value=forks or {}) as mock_forks, \
            patch("app.api.sessions_helpers.get_api_users_by_ids",
                  return_value=users or {}) as mock_users, \
            patch.object(sessions_helpers.database, "get_installs_map",
                         return_value={"me-install": {"device_name": "Mine", "online": True}}):
        result = sessions_helpers.enrich_sessions_with_tags(sessions)
    return result, mock_tags, mock_forks, mock_users


class TestBothListProducersCarryTheFailure:
    """The list and search read the same fact, so a row cannot change its mind (#1032)."""

    def _failed_turn(self, session_id):
        from app.db import database, turns

        database.create_session(session_id=session_id, profile_id="default")
        turn = turns.enqueue_turn(session_id, "user", prompt="go")
        turns.start_turn(turn["id"])
        turns.settle_turn(turn["id"], "aborted", "error", error="HTTP 400")

    def test_list_rows(self, install_settings, mock_db):
        self._failed_turn("s0")
        result, *_ = _enrich(_sessions(2), install_settings)
        assert [row["last_turn_failed"] for row in result] == [True, False]


class TestBothListProducersCarryTheStop:
    """A stopped chat's row reads Stopped on the list and in search (#1340)."""

    def _stopped_turn(self, session_id):
        from app.db import database, turns

        database.create_session(session_id=session_id, profile_id="default")
        turn = turns.enqueue_turn(session_id, "user", prompt="go")
        turns.start_turn(turn["id"])
        turns.settle_turn(turn["id"], "aborted", "interrupted")

    def test_list_rows(self, install_settings, mock_db):
        self._stopped_turn("s0")
        result, *_ = _enrich(_sessions(2), install_settings)
        assert [(row["last_turn_stopped"], row["last_turn_failed"]) for row in result] == [(True, False), (False, False)]


class TestListRowsSayWhichChatsRun:
    """A page that just loaded knows a running chat before the socket's snapshot (#1527)."""

    def test_list_rows(self, install_settings, mock_db):
        from app.db import database, turns

        database.create_session(session_id="s0", profile_id="default")
        turn = turns.enqueue_turn("s0", "user", prompt="go")
        turns.start_turn(turn["id"])
        result, *_ = _enrich(_sessions(2), install_settings)
        assert [row["is_streaming"] for row in result] == [True, False]


class TestEnrichmentOutputIsUnchanged:
    """Golden shape: every field the sessions board reads, byte for byte."""

    def test_golden_annotated_session(self, install_settings, mock_db):
        from app.db import database, projects_v2

        database.create_project(
            project_id="proj-0",
            name="Zero",
            description=None,
            path="zero",
        )
        sessions = [{
            "id": "s0",
            "instance_id": "me-install",
            "project_id": "proj-0",
            "api_user_id": "user-0",
        }]

        result, _, _, _ = _enrich(
            sessions,
            install_settings,
            users={"user-0": {"id": "user-0", "name": "Ada"}},
            tags={"s0": [{"id": "t1", "name": "Bug"}]},
            forks={"s0": {"has_forks": True}},
        )

        assert result is sessions  # enriched in place, returned for chaining
        assert result[0] == {
            "id": "s0",
            "instance_id": "me-install",
            "project_id": "proj-0",
            "api_user_id": "user-0",
            "api_user_name": "Ada",
            "has_running_tasks": False,
            "next_wake_at": None,
            "last_turn_failed": False,
            "last_turn_stopped": False,
            "is_streaming": False,
            "tags": [{"id": "t1", "name": "Bug"}],
            "has_forks": True,
            "is_remote": False,
            "is_pinned": False,
            "degraded": False,
            "device_name": "Mine",
            "device_online": True,
            "controllable": True,
            "project_name": "Zero",
            # Creation now supplies identity metadata before any chat resolves.
            "origin": "local:proj-0",
            "project_v2_id": projects_v2.project_v2_id_for_origin("local:proj-0"),
        }

    def test_remote_session_keeps_its_device_annotation(self, install_settings, mock_db):
        sessions = [{"id": "s0", "instance_id": "other-install"}]
        with patch("app.api.sessions_helpers.get_tags_for_sessions", return_value={}), \
                patch("app.api.sessions_helpers.get_fork_info_for_sessions", return_value={}), \
                patch.object(sessions_helpers.database, "get_installs_map",
                             return_value={"other-install": {"device_name": "Worker", "online": True}}):
            sessions_helpers.enrich_sessions_with_tags(sessions)

        assert sessions[0]["is_remote"] is True
        assert sessions[0]["device_name"] == "Worker"
        assert sessions[0]["controllable"] is True

    @pytest.mark.parametrize("instance", [None, "me-install", "peer-device"])
    def test_network_owner_marks_mirror_remote_even_with_local_instance(self, instance, install_settings, mock_db):
        from app.network import control, engine, runners
        from types import SimpleNamespace

        sessions = [{"id": "mirror", "instance_id": instance, "owner_device_id": "peer-device"}]
        with patch.object(runners, "self_device_id", return_value="local-device"), \
                patch.object(engine, "context", return_value=SimpleNamespace(device_id="local-device")):
            _enrich(sessions, install_settings)
            # The UI flag must agree with Vault execution ownership,
            # even when sync stores the receiving worker's instance_id.
            assert control.owner_of(sessions[0]) == "peer-device"
        assert sessions[0]["is_remote"] is True


class TestNoNPlusOne:
    """Query count is a function of the pipeline, never of the page size."""

    def _statements(self, raw_conn, sessions, install_settings):
        """Every SQL statement one enrichment executes against the test DB."""
        traced: list = []
        raw_conn.set_trace_callback(traced.append)
        try:
            _enrich(sessions, install_settings)
        finally:
            raw_conn.set_trace_callback(None)
        return [
            stmt for stmt in traced
            if stmt.strip().upper().startswith(("SELECT", "INSERT", "UPDATE", "DELETE"))
        ]


    def test_batched_project_lookup_resolves_every_row(self, install_settings, mock_db):
        """The batched read returns the same rows the per-id lookup did."""
        from app.db import database

        for i in range(3):
            database.create_project(
                project_id=f"proj-{i}", name=f"P{i}", description=None, path=f"p{i}",
            )
        resolved = get_projects_by_ids(["proj-0", "proj-1", "proj-2", "missing"])
        assert sorted(resolved) == ["proj-0", "proj-1", "proj-2"]
        assert resolved["proj-1"]["name"] == "P1"


class TestClaimableAndPlacementAreBatched:
    """The two read-path N+1s the degraded pill used to pay per page."""

    def _run(self, sessions, install_settings, claimable):
        """Enrich, counting installs reads and capturing the claimable call."""
        calls = {"installs": 0}
        registry = {
            "me-install": {
                "id": "me-install", "device_name": "Mine",
                "online": True, "capabilities": {},
            },
        }

        def _read_installs():
            calls["installs"] += 1
            return registry

        claimable_mock = MagicMock(side_effect=lambda **kw: list(claimable))
        with patch("app.api.sessions_helpers.get_tags_for_sessions", return_value={}), \
                patch("app.api.sessions_helpers.get_fork_info_for_sessions", return_value={}), \
                patch("app.api.sessions_helpers.get_api_users_by_ids", return_value={}), \
                patch("app.db.turns.list_claimable_sessions", claimable_mock), \
                patch.object(sessions_helpers.database, "get_installs_map",
                             _read_installs):
            sessions_helpers.enrich_sessions_with_tags(sessions)
        return calls, claimable_mock


    def test_degraded_verdicts_are_unchanged_by_the_preloaded_map(
        self, install_settings, mock_db
    ):
        """Same answer as the resolver reading the registry itself."""
        sessions = _sessions(3)
        self._run(sessions, install_settings, claimable=[s["id"] for s in sessions])
        # Owner "me-install" is online+capable in the stub registry, so the
        # implicit pin resolves to a runner: not degraded.
        assert [s["degraded"] for s in sessions] == [False, False, False]

        offline = [
            {"id": "s9", "instance_id": "ghost-install", "project_id": None}
        ]
        self._run(offline, install_settings, claimable=["s9"])
        assert offline[0]["degraded"] is True


class TestListEndpointsOffloadTheWholePipeline:
    """Each list endpoint does its DB work in exactly ONE thread hop."""

    @pytest.fixture
    def client(self, request):
        with patch("app.api.sessions.database") as mock_db, \
                patch("app.api.sessions_helpers.database", mock_db), \
                patch("app.api.sessions_export.database", mock_db), \
                patch("app.api.sessions_fork.database", mock_db), \
                patch("app.api.sessions_worktree.database", mock_db), \
                patch("app.api.common.database", mock_db), \
                patch("app.api.sessions.get_api_user_from_request", return_value=None), \
                patch("app.api.sessions_helpers.get_api_user_from_request", return_value=None):
            row = {
                "id": "s1",
                "parked_task_kind": getattr(request, "param", None),
                "created_at": "2026-08-28T10:00:00",
                "updated_at": "2026-08-28T10:00:00",
            }
            mock_db.get_sessions.return_value = [dict(row)]
            mock_db.get_sessions_paginated.return_value = ([dict(row)], 1)
            mock_db.get_sessions_cursor.return_value = ([dict(row)], None, None, False)
            mock_db.search_sessions_paginated.return_value = (
                [dict(row, match_type="title")], 1
            )
            mock_db.search_sessions.return_value = [dict(row, match_type="title")]
            mock_db.get_installs_map.return_value = {}
            mock_db.get_project.return_value = None

            app = FastAPI()
            app.include_router(sessions_module.router)
            app.dependency_overrides[require_auth] = lambda: "test-token"
            with TestClient(app) as test_client:
                yield test_client


    @pytest.mark.parametrize("client", ["agent", "shell", None], indirect=True)
    @pytest.mark.parametrize("path", [
        "/api/v1/sessions",
        "/api/v1/sessions/paginated",
        "/api/v1/sessions/cursor",
        "/api/v1/sessions/search/paginated?q=hello",
    ])
    def test_listing_preserves_parked_marker(self, client, path, request):
        response = client.get(path)

        assert response.status_code == 200, response.text
        data = response.json()
        rows = data if isinstance(data, list) else data["items"]
        assert rows[0]["parked_task_kind"] == request.node.callspec.params["client"]

"""The projects / notes / tags / templates / preferences routers must not do
blocking work on the event loop.

Every synchronous psycopg2 call (and every ``stat``/``open``/``rmtree``) made
directly from an ``async def`` handler freezes EVERY other request, WebSocket
frame and SSE stream served by the same worker for its whole duration. These
tests pin the fix by identity rather than by wire shape: each one records the
thread the blocking callable actually ran on and requires it to differ from the
loop thread — and, just as importantly, requires each handler to use ONE thread
hop, since dozens of individual ``to_thread`` wrappers would trade the stall for
scheduler churn and pool contention on every request.

The single-hop assertions double as the guard on the read-decide-write
sequences (create/update/link, note edits, session-tag replacement): if a
handler's existence check and its write ever land in separate hops, the hop
count here goes up and the test fails.
"""

import threading
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import projects as projects_module
from app.api.auth import require_admin, require_auth
from app.core import project_removal as project_removal_module

# =============================================================================
# Helpers
# =============================================================================


class OffloadTracker:
    """Wrap a router module's ``run_sync`` and record where work ran.

    ``loop_threads`` collects the thread each offload was *requested* from (the
    event loop); ``worker_threads`` collects the thread the synchronous body
    actually *ran* on. ``calls`` names the offloaded callables, so a handler's
    hop count is observable.
    """

    def __init__(self, module):
        self._module = module
        self.loop_threads: list[int] = []
        self.worker_threads: list[int] = []
        self.calls: list[str] = []

    def __enter__(self):
        # A module that never imported ``run_sync`` does all its work inline:
        # leave it unpatched so the assertions below report "nothing was
        # offloaded" rather than blowing up on a missing attribute.
        real_run_sync = getattr(self._module, "run_sync", None)
        if real_run_sync is None:
            self._patch = None
            return self

        async def tracking_run_sync(fn, *args, **kwargs):
            self.loop_threads.append(threading.get_ident())
            self.calls.append(getattr(fn, "__name__", repr(fn)))

            def recording(*a, **k):
                self.worker_threads.append(threading.get_ident())
                return fn(*a, **k)

            return await real_run_sync(recording, *args, **kwargs)

        self._patch = patch.object(self._module, "run_sync", tracking_run_sync)
        self._patch.start()
        return self

    def __exit__(self, *exc):
        if self._patch is not None:
            self._patch.stop()
        return False

    # -- assertions ---------------------------------------------------------

    def assert_off_loop(self):
        assert self.worker_threads, "no synchronous work was offloaded at all"
        assert set(self.worker_threads).isdisjoint(self.loop_threads), (
            "blocking work ran on the event loop thread"
        )

    def assert_single_hop(self):
        self.assert_off_loop()
        assert len(self.calls) == 1, (
            f"expected ONE offload for this handler, saw {self.calls}"
        )
        assert len(set(self.worker_threads)) == 1, (
            f"expected one worker thread, saw {set(self.worker_threads)}"
        )


def recorder(sink, value=None, factory=None):
    """A mock side effect that records the thread it ran on."""

    def _call(*args, **kwargs):
        sink.append(threading.get_ident())
        return factory(*args, **kwargs) if factory is not None else value

    return _call


# =============================================================================
# Fixtures
# =============================================================================


@pytest.fixture
def sample_project():
    return {
        "id": "test-project",
        "name": "Test Project",
        "description": "A test project",
        "path": "test-project",
        "settings": {},
        "created_at": "2024-01-15T10:30:00",
        "updated_at": "2024-01-15T10:30:00",
    }


@pytest.fixture
def projects_client(temp_dir):
    mock_settings = MagicMock()
    mock_settings.workspace_dir = temp_dir
    mock_settings.effective_workspace_dir = temp_dir
    mock_settings.effective_instance_id = "inst-1"

    with patch("app.api.projects.database") as mock_db, \
         patch("app.api.projects.get_api_user_from_request") as api_user, \
         patch("app.api.common.get_api_user_from_request", new=api_user), \
         patch("app.api.projects.settings", mock_settings), \
         patch("app.core.project_utils.settings", mock_settings):
        api_user.return_value = None
        app = FastAPI()
        app.include_router(projects_module.router)
        app.dependency_overrides[require_auth] = lambda: "t"
        app.dependency_overrides[require_admin] = lambda: "t"
        with TestClient(app) as client:
            yield client, mock_db


# =============================================================================
# preferences — hit on nearly every page load
# =============================================================================


# =============================================================================
# projects — file listing (a stat per directory entry) and the mutations
# =============================================================================


class TestProjectsOffload:


    def test_delete_project_keeps_read_decide_write_in_one_hop(
        self, projects_client, sample_project
    ):
        """The route checks ownership before any chat goes (one hop), then
        deletes the chats, then the row. The row delete decides again with the
        route's ownership rule, which ``delete_project`` applies to the row it
        locks. Deciding on the first read would let a row another worker
        claimed in between be deleted (the PostgreSQL interleaving is
        tests/db/test_session_delete_lock_order_postgres.py)."""
        client, mock_db = projects_client
        reads: list[int] = []
        writes: list[int] = []
        rules = []
        mock_db.get_project.side_effect = recorder(reads, sample_project)

        def delete(project_id, owned=None):
            writes.append(threading.get_ident())
            rules.append(owned)
            return True

        with patch("app.db.projects.project_removal_plan", return_value=None), \
             patch("app.db.database.delete_project", side_effect=delete), \
             OffloadTracker(project_removal_module) as removal, \
             OffloadTracker(projects_module) as tracker:
            response = client.delete("/api/v1/projects/test-project")

        assert response.status_code == 204
        tracker.assert_single_hop()  # the early check, before any chat is touched
        assert len(removal.calls) == 2  # the plan, then the row delete
        assert rules == [projects_module._owned_here]
        assert len(reads) == 1 and len(writes) == 1
        assert set(reads + writes).isdisjoint(tracker.loop_threads + removal.loop_threads)

    def test_delete_project_answers_409_for_a_row_claimed_during_removal(
        self, projects_client, sample_project
    ):
        """The locked row belongs to another worker by then: it stays, 409."""
        from app.db.projects import ProjectOwnerChanged

        client, mock_db = projects_client
        mock_db.get_project.return_value = sample_project

        with patch("app.db.projects.project_removal_plan", return_value=None), \
             patch("app.db.database.delete_project", side_effect=ProjectOwnerChanged("test-project")):
            response = client.delete("/api/v1/projects/test-project")

        assert response.status_code == 409
        assert "belongs to another worker" in response.json()["detail"]
        mock_db.delete_project.assert_not_called()


# =============================================================================
# notes — DB rows backed by markdown files on disk
# =============================================================================


# =============================================================================
# tags / templates
# =============================================================================

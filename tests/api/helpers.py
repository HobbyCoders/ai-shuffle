"""Helpers and fixtures copied across several API test files.

A plain module: import what you need explicitly. ``app`` (the sessions router
alone) needs the importing file to define its own ``mock_database`` fixture;
``client`` wraps whichever ``app`` fixture the importing file has.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.api.auth import require_auth
from app.api.sessions import router as sessions_router


def fake_request(api_user=None):
    """A stand-in ``Request`` carrying only ``state.api_user``."""
    return SimpleNamespace(state=SimpleNamespace(api_user=api_user))


@pytest.fixture
def mock_api_user():
    """Patch the sessions API's user lookup; ``None`` means admin."""
    with patch("app.api.sessions.get_api_user_from_request") as mock, \
            patch("app.api.sessions_helpers.get_api_user_from_request", new=mock):
        mock.return_value = None  # admin
        yield mock


@pytest.fixture
def app(mock_database, mock_api_user):
    """The sessions router alone, with auth overridden."""
    app = FastAPI()
    app.include_router(sessions_router)
    app.dependency_overrides[require_auth] = lambda: "test-session-token"
    yield app


@pytest.fixture
def client(app):
    """A TestClient for the importing file's ``app`` fixture."""
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def fork_client(mock_db):
    """A client for the fork router alone, signed in as the owner."""
    from app.api.sessions_fork import fork_router

    def owner_login(request: Request):
        request.state.is_admin = True
        return "t"

    application = FastAPI()
    application.include_router(fork_router)
    application.dependency_overrides[require_auth] = owner_login
    with TestClient(application) as c:
        yield c


@pytest.fixture
def sample_project():
    """Sample project data."""
    return {
        "id": "test-project",
        "name": "Test Project",
        "description": "A test project",
        "path": "test-project",
        "settings": {},
        "created_at": "2024-01-15T10:30:00",
        "updated_at": "2024-01-15T10:30:00"
    }


class Surface:
    """Test-only trusted listener boundary. HTTP headers cannot set this mark."""
    def __init__(self, app, ingress):
        self.app, self.ingress = app, ingress

    async def __call__(self, scope, receive, send):
        if self.ingress is not None:
            scope['shuffle.ingress'] = self.ingress
        await self.app(scope, receive, send)


@pytest.fixture(autouse=True)
def not_streaming():
    """No lease-valid active run, so the streaming gate never blocks."""
    with patch("app.core.streaming_status.has_active_run", return_value=False):
        yield

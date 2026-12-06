"""A failed close of the deadline's private descriptor is not a failed commit (#1002).

A preview run logged ``session_lookup_unavailable`` with ``OSError EBADF`` raised
from ``disarm``: the lookup's read had finished, then closing the watchdog's
private duplicate failed and replaced that result. These tests close the
duplicate behind the watchdog on purpose. That is injected, so it proves the path
from a closed descriptor to each refusal; it does not identify what closed the
descriptor in that run.
"""
from __future__ import annotations

import errno
import logging
import os
import socket
from typing import Iterator

import psycopg2
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api.auth import require_auth
from app.api.preferences import require_preference_write
from app.core import owner_auth, preview_access
from app.core.config import settings
from app.db import base, commit_deadline, sessions
from app.serve import IngressApplication
from tests.db.test_commit_deadline_postgres import private_db, private_pool  # noqa: F401

SESSION = "sess-commit-close"
LOCAL, REMOTE, PREVIEW = 8000, 8001, 8002


def _close_behind(sock: socket.socket) -> None:
    """What a double close elsewhere does: the number goes, the object still has it."""
    os.close(sock.fileno())


@pytest.fixture(autouse=True)
def _quiet_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(commit_deadline, "_close_failure_log", (None, 0))


@pytest.fixture
def stray_close_on_arm(monkeypatch: pytest.MonkeyPatch):
    """Close the duplicate behind the watchdog on the ``target``-th arm only."""
    real = commit_deadline._watchdog.arm
    state = {"arms": 0, "closed": 0, "target": None}

    def arm(fd: int, seconds: float) -> socket.socket:
        sock = real(fd, seconds)
        state["arms"] += 1
        if state["arms"] == state["target"]:
            _close_behind(sock)
            state["closed"] += 1
        return sock

    monkeypatch.setattr(commit_deadline._watchdog, "arm", arm)
    return state


# ---------------------------------------------------------------------------
# The commit's own outcome survives
# ---------------------------------------------------------------------------

def test_stray_close_leaves_a_finished_commit_committed(private_pool, stray_close_on_arm) -> None:
    with base.get_db() as conn:
        conn.cursor().execute("CREATE TABLE IF NOT EXISTS close_probe (id int PRIMARY KEY)")
        conn.cursor().execute("TRUNCATE close_probe")

    stray_close_on_arm.update(arms=0, target=1)
    with base.get_db() as conn:
        conn.cursor().execute("INSERT INTO close_probe VALUES (1)")
    assert stray_close_on_arm["closed"] == 1

    # Durable, and the connection and its pool slot stay in service.
    with base.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM close_probe")
        assert cursor.fetchall() == [{"id": 1}]


def test_stray_close_does_not_hide_a_real_commit_error(private_pool, stray_close_on_arm) -> None:
    with base.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("CREATE TABLE IF NOT EXISTS close_parent (id int PRIMARY KEY)")
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS close_child (parent int REFERENCES close_parent(id) "
            "DEFERRABLE INITIALLY DEFERRED)")

    stray_close_on_arm.update(arms=0, target=1)
    with pytest.raises(psycopg2.errors.ForeignKeyViolation):
        with base.get_db() as conn:
            conn.cursor().execute("INSERT INTO close_child VALUES (404)")
    assert stray_close_on_arm["closed"] == 1


# ---------------------------------------------------------------------------
# The deadline keeps working, and the failure stays visible
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# A failing log sink changes nothing either
# ---------------------------------------------------------------------------

class _BrokenSink(logging.Handler):
    """A handler whose emit raises reaches the caller: logging only guards its own."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.calls = 0

    def emit(self, record: logging.LogRecord) -> None:
        # base.py shares this logger; only this module's lines are under test.
        if record.module == "commit_deadline":
            self.calls += 1
            raise OSError(errno.ENOSPC, "log sink failed")


@pytest.fixture
def broken_log_sink() -> Iterator[_BrokenSink]:
    sink = _BrokenSink()
    commit_deadline.logger.addHandler(sink)
    try:
        yield sink
    finally:
        commit_deadline.logger.removeHandler(sink)


def test_broken_log_sink_leaves_a_finished_commit_committed(
    private_pool, stray_close_on_arm, broken_log_sink,
) -> None:
    with base.get_db() as conn:
        conn.cursor().execute("CREATE TABLE IF NOT EXISTS close_probe (id int PRIMARY KEY)")
        conn.cursor().execute("TRUNCATE close_probe")

    stray_close_on_arm.update(arms=0, target=1)
    with base.get_db() as conn:
        conn.cursor().execute("INSERT INTO close_probe VALUES (2)")
    assert stray_close_on_arm["closed"] == 1
    assert broken_log_sink.calls == 1

    with base.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM close_probe")
        assert cursor.fetchall() == [{"id": 2}]


def test_broken_log_sink_does_not_hide_a_real_commit_error(
    private_pool, stray_close_on_arm, broken_log_sink,
) -> None:
    with base.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("CREATE TABLE IF NOT EXISTS close_parent (id int PRIMARY KEY)")
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS close_child (parent int REFERENCES close_parent(id) "
            "DEFERRABLE INITIALLY DEFERRED)")

    stray_close_on_arm.update(arms=0, target=1)
    with pytest.raises(psycopg2.errors.ForeignKeyViolation):
        with base.get_db() as conn:
            conn.cursor().execute("INSERT INTO close_child VALUES (404)")
    assert stray_close_on_arm["closed"] == 1
    assert broken_log_sink.calls == 1


# ---------------------------------------------------------------------------
# The real lookup, through the real listener and auth
# ---------------------------------------------------------------------------

@pytest.fixture
def preview_app(private_pool, tmp_path, monkeypatch):
    with base.get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS sessions (id text PRIMARY KEY, api_user_id text, "
            "is_worker boolean DEFAULT false, parent_session_id text)")
        cursor.execute("INSERT INTO sessions (id) VALUES (%s) ON CONFLICT DO NOTHING", (SESSION,))
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "shuffle_local_access", True)
    monkeypatch.setattr(owner_auth, "trusted_lan", lambda: True)
    preview_access._denial_log.clear()

    app = FastAPI()
    writes: list[str] = []

    @app.get("/api/v1/models")
    def models(token: str = Depends(require_auth)):
        return {"auth": token}

    @app.get("/api/v1/agents")
    def agents(token: str = Depends(require_auth)):
        return {"auth": token}

    @app.put("/api/v1/preferences/{key}")
    def write(key: str, token: str = Depends(require_preference_write)):
        writes.append(key)
        return {"key": key}

    client = TestClient(IngressApplication(app, LOCAL, REMOTE, PREVIEW),
                        base_url=f"http://172.17.0.2:{PREVIEW}", client=("172.17.0.2", 54321),
                        raise_server_exceptions=False)
    client.cookies.set(preview_access.cookie_name(), preview_access.mint(SESSION))
    yield client, writes
    preview_access._denial_log.clear()


@pytest.mark.skipif(os.name == "nt", reason="closes a raw socket descriptor by number")
@pytest.mark.parametrize("path", ["/api/v1/models", "/api/v1/agents"])
@pytest.mark.parametrize("lookup", [1, 2], ids=["ingress", "enforce_limits"])
def test_stray_close_during_any_lookup_does_not_refuse_a_read(
    preview_app, stray_close_on_arm, path: str, lookup: int,
) -> None:
    """Before the fix: ingress answered 403 (the agents symptom), grant 401 (the
    models symptom). enforce_limits answered 200, having lost its ceiling. Grant
    no longer looks at all; the next test pins that."""
    client, _ = preview_app
    stray_close_on_arm.update(arms=0, target=lookup)

    response = client.get(path)

    assert stray_close_on_arm["closed"] == 1
    assert response.status_code == 200


def test_one_request_looks_up_the_session_only_at_the_listener_and_the_limits(
    preview_app, stray_close_on_arm,
) -> None:
    """Later checks reuse the decision, so no later lookup can change it."""
    client, _ = preview_app
    stray_close_on_arm.update(arms=0, target=None)

    assert client.get("/api/v1/models").status_code == 200
    assert stray_close_on_arm["arms"] == 2

    stray_close_on_arm.update(arms=0)
    response = client.put("/api/v1/preferences/composer.modelFast.claude-opus-5",
                          headers={"Origin": f"http://172.17.0.2:{PREVIEW}"})
    assert response.status_code == 403
    assert stray_close_on_arm["arms"] == 2


@pytest.mark.skipif(os.name == "nt", reason="closes a raw socket descriptor by number")
@pytest.mark.parametrize("lookup", [1, 2], ids=["ingress", "enforce_limits"])
def test_stray_close_during_any_lookup_keeps_preview_writes_refused(
    preview_app, stray_close_on_arm, lookup: int,
) -> None:
    """Before the fix the fourth lookup, in the write guard, let the write through."""
    client, writes = preview_app
    stray_close_on_arm.update(arms=0, target=lookup)

    response = client.put("/api/v1/preferences/composer.modelFast.claude-opus-5",
                          headers={"Origin": f"http://172.17.0.2:{PREVIEW}"})

    assert stray_close_on_arm["closed"] == 1
    assert response.status_code == 403
    assert writes == []


def test_a_revoked_session_is_still_refused_at_every_new_request(preview_app) -> None:
    client, _ = preview_app
    assert client.get("/api/v1/models").status_code == 200
    with base.get_db() as conn:
        conn.cursor().execute("DELETE FROM sessions WHERE id = %s", (SESSION,))
    try:
        assert client.get("/api/v1/models").status_code == 403
    finally:
        with base.get_db() as conn:
            conn.cursor().execute("INSERT INTO sessions (id) VALUES (%s)", (SESSION,))

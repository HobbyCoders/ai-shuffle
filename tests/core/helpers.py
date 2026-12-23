"""Plain helpers and fixtures copied across several tests/core files.

Import what you need explicitly. A fixture here applies only in the modules
that import it, autouse ones included.
"""
import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from app.db import database
from app.db.base import get_db

FIXTURES = Path(__file__).resolve().parents[2] / "fluid" / "tests" / "fixtures"


def make_profile(profile_id, config):
    """Create a profile named after its id in the test DB."""
    return database.create_profile(
        profile_id=profile_id,
        name=profile_id,
        description=None,
        config=config,
    )


def new_session(profile_id="default"):
    """Create a session with a random ``sess-`` id and return the id."""
    session_id = f"sess-{uuid.uuid4()}"
    database.create_session(session_id=session_id, profile_id=profile_id)
    return session_id


def query_profile(config=None):
    """An in-memory profile dict for ``build_options``-style calls."""
    cfg = {"model": "opus", "tools_preset": "claude_code"}
    if config:
        cfg.update(config)
    return {"id": "t", "config": cfg}


def make_pump(events):
    """An async-generator factory that yields ``events`` and ignores its kwargs."""
    async def _impl(**kwargs):
        for e in events:
            yield e
    return _impl


def git(path, *args):
    return subprocess.run(["git", *args], cwd=path, check=True, capture_output=True, text=True).stdout.strip()


def clone(origin, path):
    git(path.parent, "clone", str(origin), str(path))
    git(path, "config", "user.name", "Remote Test")
    git(path, "config", "user.email", "remote@example.test")
    return path


def commit(path, name, text):
    (path / name).write_text(text)
    git(path, "add", name)
    git(path, "commit", "-m", name)
    return git(path, "rev-parse", "HEAD")


def remote_tip(path, branch):
    out = git(path, "ls-remote", "origin", f"refs/heads/{branch}").split()
    return out[0] if out else None


@pytest.fixture(autouse=True)
def no_credential_prompts(monkeypatch):
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.setenv("GCM_INTERACTIVE", "never")


def symlinks_supported() -> bool:
    """Probe whether this process can create symlinks.

    On Windows, os.symlink raises OSError (WinError 1314) unless Developer Mode
    is on or the process is elevated. Detect the capability by actually trying to
    create one in a throwaway temp dir so the symlink-dependent tests skip with a
    clear reason on unprivileged runners instead of failing (issue #620).
    """
    try:
        with tempfile.TemporaryDirectory() as d:
            link = os.path.join(d, "probe_link")
            os.symlink(os.path.join(d, "probe_target"), link)
            os.remove(link)
        return True
    except (OSError, NotImplementedError, AttributeError):
        return False


def patch_user_rows(db_rows):
    """Patch the narrow user-row read with rows given in DB-row form.

    ``cost_utils`` no longer runs ``SELECT * FROM session_messages`` per cache
    miss — it reads only ``(content, profile_id, metadata)`` for the session's
    USER rows. These tests still express their fixtures as full DB rows, so
    this converts them the same way the projection would.
    """
    return patch(
        "app.core.cost_utils._load_user_message_rows",
        return_value=[
            (
                r.get("content", ""),
                r.get("profile_id"),
                r.get("metadata") if isinstance(r.get("metadata"), dict) else None,
            )
            for r in db_rows
            if r.get("role") == "user"
        ],
    )


def insert_fluid_nodes(session_id, nodes):
    """Write a session and its nodes exactly as PgFluidStore would."""
    from psycopg2.extras import Json

    from app.db.base import get_cursor, get_db

    with get_db() as conn:
        cursor = get_cursor(conn)
        cursor.execute(
            "INSERT INTO fluid_sessions (session_id, head_node_id, created_at) "
            "VALUES (%s, %s, %s)",
            (session_id, nodes[-1][0], 1000.0),
        )
        for i, (node_id, parent_id, message) in enumerate(nodes):
            cursor.execute(
                "INSERT INTO fluid_session_nodes "
                "(session_id, node_id, parent_id, ts, message) "
                "VALUES (%s, %s, %s, %s, %s)",
                (session_id, node_id, parent_id, 1000.0 + i, Json(message)),
            )


def without_cache_control(messages: list) -> list:
    """Messages without Anthropic's rolling ``cache_control`` breakpoint.

    The client marks the newest message as the cache breakpoint on every call,
    so the marker moves forward each turn by design; it is not message content.
    """
    def strip(value):
        if isinstance(value, dict):
            return {k: strip(v) for k, v in value.items() if k != "cache_control"}
        if isinstance(value, list):
            return [strip(v) for v in value]
        return value
    return strip(messages)


def user_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    return "".join(block.get("text", "") for block in content or [] if isinstance(block, dict))


def deliver_queued_replies(conn):
    """Command results are queued for their chat (#1400); deliver them before asserting."""
    send = conn.send_message

    async def send_and_deliver(message):
        ok = await send(message)
        while conn._reply_tasks:
            await asyncio.gather(*tuple(conn._reply_tasks))
            # A gather of finished tasks returns without yielding (Python 3.12),
            # so let their set-discard callbacks run or this loop spins (#1458).
            await asyncio.sleep(0)
        return ok

    conn.send_message = send_and_deliver
    return conn


@pytest.fixture(autouse=True)
def _isolated_home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("FLUID_GUIDANCE_HOME", str(home))


def load_fake_provider_server():
    name = "fake_provider_server"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, FIXTURES / "fake_provider_server.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def insert_raw_agent(agent_id, config):
    """Store a row the way an older build (or an older peer) left it."""
    with get_db() as conn:
        conn.cursor().execute(
            "INSERT INTO agents (id, name, description, config, is_builtin, mcp_tools, "
            "created_at, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (agent_id, agent_id, None, json.dumps(config), False, "[]",
             "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
        )


def raw_agent_config(agent_id):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT config FROM agents WHERE id = %s", (agent_id,))
        raw = cursor.fetchone()["config"]
    return json.loads(raw) if isinstance(raw, str) else raw


@pytest.fixture(autouse=True)
def _existing_wake_profile(mock_db):
    from app.db import database

    database.create_profile("pr", "Wake agent", None, {})


@pytest.fixture(autouse=True)
def _reset_wakeup_timers():
    from app.core import wakeup_service
    yield
    for task in list(wakeup_service._timers.values()):
        task.cancel()
    wakeup_service._timers.clear()


@pytest.fixture
def workspace_root(tmp_path, monkeypatch):
    """Redirect the runner's workspace root (hence checkout root) to tmp_path."""
    from app.core import config
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setitem(config._runtime_overrides, "workspace_dir", root)
    return root


async def take_alert(session_id: str, explicit_id: str | None = None, *, fresh: bool = False) -> dict[str, Any]:
    """The attention dispatcher without a relay: an alert records what it covers, as its transaction does."""
    from app.db import agent_posts

    with get_db() as conn:
        agent_posts.waiting(conn.cursor(), session_id, explicit_id)
    return {"sent": False}

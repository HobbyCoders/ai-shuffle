"""
Pytest configuration and shared fixtures for AI Shuffle tests.

This module provides:
- In-memory SQLite database for isolation
- FastAPI TestClient for API testing
- Mock auth helpers
- Temporary directories for file operations
"""

import os
import re
import sys
import sqlite3
import tempfile
import pytest
from pathlib import Path
from types import SimpleNamespace
from typing import Generator
from unittest.mock import patch, AsyncMock

# Add the project root to the path
sys.path.insert(0, str(Path(__file__).parent.parent))
# Prefer this checkout's fluid over any installed copy: without PYTHONPATH=fluid
# an older site-packages fluid shadows it and tests fail on missing attributes.
sys.path.insert(0, str(Path(__file__).parent.parent / "fluid"))

# Set test environment variables before importing app modules.
# A test process must never load the launching worker's private env file.
os.environ.pop("AI_SHUFFLE_ENV_FILE", None)
os.environ["TESTING"] = "1"
# Never read a descriptor from the user's live DATA_DIR during collection or
# fixture setup. Disposable PostgreSQL jobs opt in below with TEST_POSTGRES_DSN.
_TEST_DATA = tempfile.TemporaryDirectory(prefix="shuffle-tests-")
os.environ["DATA_DIR"] = _TEST_DATA.name
# The FastAPI TestClient issues same-origin requests but sends no Origin/Referer
# header and reports a client host of "testclient" (not localhost), so the CSRF
# middleware would reject every state-changing request (POST/PUT/DELETE/PATCH)
# with a 403. Running the main app in wildcard CORS mode puts the CSRF middleware
# into development mode, where it skips these checks — matching how the app is
# exercised locally. This must be set before app.core.config.settings is built
# below (settings reads CORS_ORIGINS from the environment at instantiation).
# The dedicated CSRF middleware tests build their own app with an explicit
# non-wildcard origin, so they are unaffected by this default. This is forced
# (not setdefault) because the host environment may export a real CORS_ORIGINS
# for the live deployment, which must not leak into the test process.
os.environ["CORS_ORIGINS"] = "*"

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def requires_symlinks(tmp_path):
    """Probe symlink capability without hiding unrelated filesystem failures."""
    target = tmp_path / "symlink-capability-target"
    target.write_text("probe", encoding="utf-8")
    try:
        (tmp_path / "symlink-capability-link").symlink_to(target)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink creation requires Developer Mode or elevation")
        raise

# ─── No host worker configuration in tests ──────────────────────────────────
# A run started from a chat on a running worker (the on-device suites,
# scripts/local_ci.py) inherits that worker's own configuration: APP_VERSION,
# TOOLS_DIR, BROWSER_MCP_ENTRY and the rest of what ``Settings`` reads. CI has
# none of these, and the tests of the defaults must see the same here. Every
# name ``Settings`` reads is dropped, except the three set above, and the global
# ``settings`` is rebuilt from the cleaned environment before any other app
# module binds it. Test-control variables (ALLOW_REAL_PG, TEST_POSTGRES_DSN,
# AI_SHUFFLE_ALLOW_REAL_CLAUDE, ...) are not settings and stay.
#
# So are the git settings (safe.bareRepository=explicit, say) a worker can hand
# its shells through GIT_CONFIG_COUNT and its numbered pairs: they outrank every
# config file, and whole runs of the git tests failed on them. A test that needs
# such settings sets its own, after this.

_GIT_SETTINGS_ENV = ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")
_TEST_SET_ENV = {"TESTING", "DATA_DIR", "CORS_ORIGINS"}
_DIRECT_ENV_READS = {
    "BROWSER_MCP_ENTRY",
    # The source supervisor reads these outside Settings. Inheriting them makes
    # container tests load the launching worker's installed image and update key.
    "SHUFFLE_HANDED_OVER", "SHUFFLE_IMAGE_DIR", "SHUFFLE_HANDOVER",
}


def settings_env_names() -> set:
    """Every environment name ``app.core.config.Settings`` reads, upper-cased."""
    from pydantic import AliasChoices
    from app.core.config import Settings

    names = set()
    for name, field in Settings.model_fields.items():
        names.add(name.upper())
        alias = field.validation_alias
        choices = alias.choices if isinstance(alias, AliasChoices) else [alias]
        names.update(choice.upper() for choice in choices if isinstance(choice, str))
    return names


def _drop_host_worker_environment() -> None:
    from app.core import config

    dropped = settings_env_names() | _DIRECT_ENV_READS
    for name in list(os.environ):
        if name.upper().startswith(_GIT_SETTINGS_ENV) or (
            name.upper() in dropped and name.upper() not in _TEST_SET_ENV
        ):
            del os.environ[name]
    config.settings = config.Settings()


_drop_host_worker_environment()

# Check after all fixture finalizers, including monkeypatch restoration.
pytest_plugins = ("tests.settings_guard",)

# ─── No real ``claude`` CLI in tests ────────────────────────────────────────
# A test that forgets to point the delegated leg at a fake would otherwise run
# the machine's real ``claude`` binary, which spends the developer's Claude
# subscription and executes model-chosen commands. On Windows this happened
# silently: ``shutil.which`` skips an extension-less shim, so the search walked
# on to ``~/.local/bin/claude.exe``. The session guard below removes every PATH
# directory that holds a ``claude`` binary, except directories inside the repo
# or the system temp dir (where tests install their own fakes). A forgotten
# patch then fails with ClaudeCliMissingError instead of billing anyone.
# Set AI_SHUFFLE_ALLOW_REAL_CLAUDE=1 to keep PATH as it is.

_CLAUDE_BINARY_NAMES = ("claude", "claude.exe", "claude.cmd", "claude.bat")


def _path_forms(path: str) -> set:
    forms = set()
    for form in (os.path.abspath(path), os.path.realpath(path)):
        forms.add(os.path.normcase(form))
    return forms


def _is_inside(path: str, roots) -> bool:
    for form in _path_forms(path):
        for root in roots:
            for root_form in _path_forms(str(root)):
                try:
                    if os.path.commonpath([form, root_form]) == root_form:
                        return True
                except ValueError:  # different drives on Windows
                    continue
    return False


def strip_real_claude_dirs(path_value: str, allowed_roots) -> str:
    """``path_value`` without the entries that hold a ``claude`` binary.

    Entries under one of ``allowed_roots`` are kept, as is every entry with no
    ``claude``, ``claude.exe``, ``claude.cmd`` or ``claude.bat`` file in it.
    """
    kept = []
    for entry in path_value.split(os.pathsep):
        if entry and not _is_inside(entry, allowed_roots) and any(
            os.path.isfile(os.path.join(entry, name)) for name in _CLAUDE_BINARY_NAMES
        ):
            continue
        kept.append(entry)
    return os.pathsep.join(kept)


def reapply_claude_guard(allowed_roots) -> bool:
    """Strip ``claude`` directories from the live PATH again; True when one was."""
    current = os.environ.get("PATH", "")
    stripped = strip_real_claude_dirs(current, allowed_roots)
    if stripped == current:
        return False
    os.environ["PATH"] = stripped
    return True


@pytest.fixture(autouse=True, scope="session")
def _no_real_claude_on_path():
    """Keep the machine's real ``claude`` CLI off PATH for the whole run."""
    if os.environ.get("AI_SHUFFLE_ALLOW_REAL_CLAUDE") == "1":
        yield
        return
    roots = (REPO_ROOT, tempfile.gettempdir())
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("PATH", strip_real_claude_dirs(os.environ.get("PATH", ""), roots))
        yield


# ─── No SQLite disk flushes in tests ────────────────────────────────────────
# The fact store asks SQLite to flush every fact write to disk, so a power cut
# cannot lose a saved memory. A test's store is thrown away, and on a slow disk
# those flushes were most of a memory test's time. The switch lives here only:
# the product has no setting that could turn its flushes off. Tests of what
# survives a crash, of WAL and of checkpoints keep real flushes with
# ``@pytest.mark.real_sqlite_flush``. ``os.fsync`` is left alone, and so are
# the Python processes a test starts. Same code in fluid/tests/conftest.py.

_FLUSH_PRAGMA = re.compile(r"\s*PRAGMA\s+(synchronous|journal_mode)\s*=", re.IGNORECASE)


class _UnflushedConnection(sqlite3.Connection):
    """A connection that never waits for the disk once it has set a journal
    or flush mode, as every fact store connection does before it writes."""

    def execute(self, sql, *args):
        pragma = _FLUSH_PRAGMA.match(sql)
        if pragma:
            done = super().execute("PRAGMA synchronous=OFF")
            if pragma[1].lower() == "synchronous":
                return done
        return super().execute(sql, *args)


@pytest.fixture(autouse=True)
def _no_sqlite_disk_flushes(request, monkeypatch):
    if request.node.get_closest_marker("real_sqlite_flush"):
        return
    real_connect = sqlite3.connect

    def connect(*args, **kwargs):
        if len(args) < 6:  # ``factory`` is the sixth positional argument
            kwargs.setdefault("factory", _UnflushedConnection)
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)


@pytest.fixture(autouse=True)
def _fal_is_offline(monkeypatch):
    """No test reaches fal.ai: each fakes its own replies, on the module's
    ``httpx`` or on ``httpx`` itself. Unfaked, fal cannot be connected to, has
    no estimate for any model (so the listed rate prices it) and no past cost.
    What the services keep per process does not cross tests either."""
    import httpx

    from app.services import fal_catalog, fal_pricing, fal_schema

    real = httpx.AsyncClient

    def refuse(request):
        raise httpx.ConnectError("fal.ai is offline in tests", request=request)

    def client(*args, **kwargs):
        if httpx.AsyncClient is not real:
            return httpx.AsyncClient(*args, **kwargs)
        return real(transport=httpx.MockTransport(refuse))

    async def no_estimate(items, api_key, *, retry=False):
        return [{"status": "unavailable", "error": {"type": "not_supported"}} for _ in items]

    async def no_history(endpoint_id, api_key):
        return None

    offline = SimpleNamespace(**{**vars(httpx), "AsyncClient": client})
    for module in (fal_catalog, fal_pricing, fal_schema):
        monkeypatch.setattr(module, "httpx", offline)
    monkeypatch.setattr(fal_pricing, "estimate", no_estimate)
    monkeypatch.setattr(fal_pricing, "typical_cost", no_history)
    fal_pricing.rates.clear()
    fal_schema.schema_service._cache.clear()
    vars(fal_catalog.catalog_service).update(vars(fal_catalog.FalCatalogService()))
    yield


@pytest.fixture(autouse=True)
def _no_real_gitlab_account(tmp_path_factory, monkeypatch):
    """GitLab reads its token from the app data folder, which tests share
    with the developer's real install. Every test starts with no GitLab
    account; a test that wants one writes it into this empty folder."""
    from app.core.gitlab_service import gitlab_service

    monkeypatch.setattr(gitlab_service, "_config_dir_override", tmp_path_factory.mktemp("gitlab-config"))
    gitlab_service.invalidate_repos_cache()
    gitlab_service._project_cache.invalidate()
    yield


@pytest.fixture(autouse=True)
def _no_peer_panel_reads_across_tests():
    control = sys.modules.get("app.network.control")
    if control is not None:
        control._panel_reads.clear()


@pytest.fixture(autouse=True)
def _no_session_admission_across_tests():
    """Which engine holds a session is per process; a test's engines end with it."""
    admission = sys.modules.get("app.core.provider.session_admission")
    if admission is not None:
        admission.clear()
    yield


# Keep admission tasks inside their loop fixture's lifetime, after dependent
# fixture cleanup but before Runner.close() can strand a release owner.
from tests._admission_cleanup import (  # noqa: F401, E402
    pytest_fixture_post_finalizer,
    pytest_fixture_setup,
    pytest_runtest_protocol,
    pytest_runtest_teardown,
)


@pytest.fixture(autouse=True)
def _no_real_claude_on_path_each_test():
    """Re-apply the session guard before every test.

    ``app.core.startup.check_prerequisites`` prepends ``~/.local/bin`` to the
    process PATH in place. A module-scoped app fixture runs it before the
    per-test ``reset_environment`` snapshot, so that snapshot — and every
    later test on the same xdist worker — would carry the real ``claude``
    again (seen as a flaky ``test_the_session_guard_left_no_real_claude_on_path``).
    """
    if os.environ.get("AI_SHUFFLE_ALLOW_REAL_CLAUDE") != "1":
        reapply_claude_guard((REPO_ROOT, tempfile.gettempdir()))
    yield


@pytest.fixture(autouse=True)
def _continuous_learner_unless_marked(request, monkeypatch):
    """Memory v3 session reflection is the default learner; the tests written
    for the continuous learner drive it through its rollback switch.
    Reflection tests carry ``@pytest.mark.memory_reflection``."""
    if request.node.get_closest_marker("memory_reflection") is None:
        monkeypatch.setenv("FLUID_MEMORY_LEARNER", "continuous")
    else:
        monkeypatch.delenv("FLUID_MEMORY_LEARNER", raising=False)


@pytest.fixture(autouse=True)
def _no_real_claude_cli_probe(monkeypatch):
    """Status endpoints must not run whatever `claude` the test machine has.

    The probe finds no CLI unless a test installs its own resolver or stubs
    ``claude_cli_status.probe``; the cache starts empty in every test.
    """
    from app.core import claude_cli_status

    def _missing():
        raise RuntimeError("The Claude Code CLI is not installed (test default).")

    monkeypatch.setattr(claude_cli_status, "_default_resolver", _missing)
    claude_cli_status.invalidate()
    yield
    # A model check started a background read of the sign-in
    # (agent_settings._probe_soon): let it end on this test's resolver, before
    # the real one is restored, so it can never run the machine's own CLI or
    # write the cache during a later test.
    agent_settings = sys.modules.get("app.core.agent_settings")
    probe = getattr(agent_settings, "_probe", None)
    if probe is not None:
        probe.join(10)
        assert not probe.is_alive(), "agent_settings' sign-in read outlived its test"
        agent_settings._probe = None
    claude_cli_status.invalidate()


@pytest.fixture(autouse=True)
def _no_claude_cli_model_list(monkeypatch):
    """Pickers start from the static registry in every test.

    A delegated turn or startup on a fake CLI captures that CLI's model list
    into a module-level cache; left behind, it relabels the aliases for every
    later test on the same worker. Tests of the list install their own.
    """
    from app.core import claude_cli_models

    monkeypatch.setattr(claude_cli_models, "_snapshot", None)
    monkeypatch.setattr(claude_cli_models, "_loaded", True)
    # A saved-login switch would start a real handshake on a thread.
    monkeypatch.setattr(claude_cli_models, "refresh_soon", lambda: None)


@pytest.fixture(autouse=True)
def _agent_credentials_ready_by_default(request, monkeypatch):
    """Turn-start tests run on a worker that is set up to start agents.

    The test machine has no signed-in CLI (see above) and no stored key, so the
    credential gate would refuse every turn. Tests of the gate itself opt out
    with ``@pytest.mark.real_agent_gate``.
    """
    # Each test starts from a fresh database, so no memoized setting (the
    # Claude Code mode, the loop guard's limits) may carry over from the last.
    from app.db.settings import invalidate_system_setting_memo
    invalidate_system_setting_memo()
    # Nor the default-model resolver's cached usage ranking.
    from app.core.credential_gate import invalidate_most_used_cache
    invalidate_most_used_cache()
    if request.node.get_closest_marker("real_agent_gate"):
        yield
        return
    from app.core import credential_gate

    monkeypatch.setattr(credential_gate, "claude_credential_ready", lambda cli=None: (True, None))
    yield


@pytest.fixture(autouse=True)
def _reset_turn_scheduler_seams():
    """No test inherits the turn scheduler's seams from an earlier test.

    ``turn_scheduler.install()`` (direct, or through the app lifespan of a
    ``with TestClient(app)``) registers a kick, a settlement hook and an
    interrupt executor at module level. Left behind, the kick runs queued
    turns for every later test on the same worker, so results depend on
    test order (#1892). Clear them before and after every test.
    """
    from app.core import session_runtime, turn_manager

    def _clear():
        turn_manager.register_kick(None)
        turn_manager.register_interrupt_executor(None)
        session_runtime.register_scheduler(None)

    _clear()
    yield
    _clear()


@pytest.fixture(autouse=True)
def _no_real_voice_model_lookup(monkeypatch):
    """Gated GPT Live engines stay hidden: no test asks api.openai.com about them.

    Tests of the availability gate replace ``_fetch_status`` themselves.
    """
    from app.core import voice_availability

    async def _not_found(api_key, model=None):
        return 404

    voice_availability.clear_cache()
    monkeypatch.setattr(voice_availability, "_fetch_status", _not_found)
    yield
    voice_availability.clear_cache()


@pytest.fixture(autouse=True)
def _test_only_memory_store(monkeypatch):
    from app.core.provider.harness_adapter import HarnessAdapter, MemoryStore
    monkeypatch.setattr(HarnessAdapter, "_test_memory_store_factory", MemoryStore)


@pytest.fixture(autouse=True)
def _loopback_owner_install(request, monkeypatch):
    """Tests run as a native install, where loopback can be the owner.

    ``owner_auth.container_install`` otherwise follows the machine running the
    tests (a Docker worker or a CI runner), so the same loopback test would
    pass on one and fail on the other. Tests of the Docker rule use the
    ``docker_install`` fixture; tests of the detection itself are marked
    ``real_install_detection``.
    """
    if request.node.get_closest_marker("real_install_detection"):
        return
    from app.core import owner_auth
    monkeypatch.setattr(owner_auth, "container_install", lambda: False)


@pytest.fixture
def docker_install(monkeypatch):
    """Run the test as the Docker image, where loopback is never the owner."""
    from app.core import owner_auth
    monkeypatch.setattr(owner_auth, "container_install", lambda: True)


@pytest.fixture(autouse=True)
def _isolated_computer_use_halt_state(monkeypatch):
    """Stop tests must not leak arbitrary session flags into another test."""
    from app.mcp.computer_use import abort
    with abort._LOCK:
        monkeypatch.setattr(abort, "_HALTED", {})
        monkeypatch.setattr(abort, "_GENERATIONS", {})

@pytest.fixture(autouse=True)
def _no_builtin_skills(tmp_path_factory, monkeypatch):
    """Keep fluid's built-in skills (``fluid/builtin_skills``) out of the skill
    and slash-command listings tests assert on. Tests of a built-in skill
    point ``builtin_skills_dir`` back at the package folder themselves."""
    empty = tmp_path_factory.mktemp("no-builtin-skills")
    monkeypatch.setattr("fluid.context.instructions.builtin_skills_dir", lambda: empty)


@pytest.fixture(autouse=True)
def _isolated_connector_package_store(tmp_path, monkeypatch):
    from app.core import connector_packages
    monkeypatch.setattr(connector_packages, "root", lambda: tmp_path / "connector-packages")


@pytest.fixture
def bundled_connector_catalog(monkeypatch):
    """Legacy service tests do not test plugin installation; package tests do."""
    from app.core import connector_packages
    monkeypatch.setattr(connector_packages, "require_installed", connector_packages.package_id)


# =============================================================================
# SAFETY: forbid opening a real Postgres pool during tests
# =============================================================================
# The application is Postgres-only and a live managed descriptor may point
# at production data. Multiple code paths will open a pool against
# it if allowed to:
#   * app.db.base.init_pool() — invoked by the FastAPI lifespan (entered by the
#     TestClient fixtures) AND directly by the PgSessionStore conformance
#     fixtures in tests/core/test_pg_session_store*.py. That conformance harness
#     TRUNCATES the session_store_* tables between contracts.
#   * Once any real pool exists, the per-test _auto_db_shim fixture stands aside
#     (see below), so the *entire* remaining suite silently runs — and mutates —
#     that database.
# The per-test shim cannot fully prevent this: module-scoped fixtures are set up
# before function-scoped ones, so init_pool() runs before the shim's no-op patch
# is active. We therefore neutralise pool creation at conftest *import* time —
# the earliest possible point, before any collection or fixture — and keep
# _pg_pool None so the in-memory SQLite shim is always used.
#
# Opt in to a real Postgres pool ONLY against a disposable test database by
# exporting ALLOW_REAL_PG=1 and TEST_POSTGRES_DSN for an explicit disposable DB.
ALLOW_REAL_PG = os.environ.get("ALLOW_REAL_PG") == "1"
if ALLOW_REAL_PG:
    from app.core.config import settings as _test_settings
    from app.db.base import parse_database_url as _parse_test_url
    _test_dsn = os.environ.get("TEST_POSTGRES_DSN", "")
    if not _test_dsn:
        raise RuntimeError("ALLOW_REAL_PG requires an explicit disposable TEST_POSTGRES_DSN")
    _test_connection = _parse_test_url(_test_dsn)
    if _test_connection["host"] not in {"127.0.0.1", "localhost"}:
        raise RuntimeError("TEST_POSTGRES_DSN must identify a disposable loopback database")
    _test_connection.update(hostaddr="127.0.0.1", options="", connect_timeout=5, sslmode="disable")
    # Instance-only injection is outside application runtime configuration.
    object.__setattr__(_test_settings, "get_database_connection", lambda: dict(_test_connection))
    # The injection reaches only modules that bind the REBUILT settings. An app
    # module imported before this file (a ``-p`` plugin, say) still holds the
    # launching worker's settings, so its pool opens the worker's own database
    # and the suite's schema set-up and DDL run there. Refuse before any test.
    _stale_settings = sorted(
        name for name, module in list(sys.modules.items())
        if name.startswith("app.")
        and isinstance(getattr(module, "settings", None), type(_test_settings))
        and getattr(module, "settings") is not _test_settings
    )
    if _stale_settings:
        raise RuntimeError(
            "ALLOW_REAL_PG: these modules were imported before tests/conftest.py and "
            "still point at the launching worker's database, not TEST_POSTGRES_DSN: "
            + ", ".join(_stale_settings)
            + ". Import app modules from tests or fixtures, not from a plugin loaded first."
        )
if not ALLOW_REAL_PG:
    from app.db import base as _db_base

    def _blocked_init_pool(*args, **kwargs):
        raise RuntimeError(
            "init_pool() is disabled in the test suite to prevent connecting to "
            "the configured Postgres database (which may be production). Tests "
            "run on the in-memory SQLite shim. Set ALLOW_REAL_PG=1 to override, "
            "with TEST_POSTGRES_DSN pointing at a disposable loopback test database."
        )

    _db_base._pg_pool = None
    _db_base.init_pool = _blocked_init_pool
    _db_base.close_pool = lambda *args, **kwargs: None


# =============================================================================
# Database Fixtures
# =============================================================================

@pytest.fixture(scope="function")
def _raw_sqlite() -> Generator[sqlite3.Connection, None, None]:
    """One in-memory SQLite connection per test, with the app schema built.

    The schema is generated from the canonical
    ``app.db.schema_postgres.create_postgres_schema`` (run through the
    dialect-translating :class:`~tests.pg_shim.ShimCursor`), so the test
    database always matches production and never drifts. See ``tests/pg_shim.py``.
    """
    from tests.pg_shim import new_sqlite_connection, close_connection

    conn = new_sqlite_connection()
    yield conn

    # issue #622: the event_gateway LISTEN daemon can call record_error ->
    # pg_shim.execute against this shared connection from its own thread. Stop
    # and join that thread BEFORE closing the connection so no cross-thread
    # statement races the close (which would segfault the interpreter, exit 139).
    try:
        from app.core.event_gateway import get_gateway

        get_gateway().stop()
    except Exception:
        pass

    # Close through the shim's race-proof path: it marks the connection closed
    # under the same lock every serialized statement holds, so any late
    # cross-thread statement raises cleanly instead of touching a freed handle.
    close_connection(conn)


@pytest.fixture(scope="function")
def test_db(_raw_sqlite: sqlite3.Connection) -> sqlite3.Connection:
    """The raw SQLite connection backing a test (for direct SQL setup/asserts)."""
    return _raw_sqlite


@pytest.fixture(scope="function", autouse=True)
def _auto_db_shim(_raw_sqlite: sqlite3.Connection, request):
    """Route the app's DB layer to the per-test SQLite connection.

    The application is PostgreSQL-only and every domain module funnels through
    ``app.db.base.get_connection`` (resolved by name inside ``get_db`` /
    ``get_cursor`` / ``transaction``) and ``app.db.database.get_connection``
    (the one module that imports it directly). Patching those two names
    redirects the *entire* DB layer to a :class:`~tests.pg_shim.ShimConnection`
    wrapping the test's SQLite database — no per-module patching needed.

    The shim stands aside ONLY when real Postgres has been explicitly opted into
    (``ALLOW_REAL_PG=1``) and a pool is actually initialised — that is the sole
    mode in which touching a real database is sanctioned. In the default (safe)
    mode ``init_pool`` is blocked at import time and ``_pg_pool`` is kept None,
    so the shim always routes here and no test can reach the configured
    Postgres database. See the safety guard at the top of this file.
    """
    from app.db import base, database
    from tests.pg_shim import ShimConnection

    if ALLOW_REAL_PG and getattr(base, "_pg_pool", None) is not None:
        yield
        return

    shim = ShimConnection(_raw_sqlite)

    def _get_connection():
        return shim

    def _noop(*args, **kwargs):
        # SAFETY: neutralise real-pool init. The FastAPI lifespan (entered by
        # the TestClient-based fixtures) calls init_pool() with the process
        # POSTGRES_* settings — which in a dev/CI sandbox point at the *live*
        # database. Without this, entering TestClient would open a real
        # connection pool to production. Tests run entirely on the SQLite shim.
        return None

    with patch.object(base, "get_connection", _get_connection), \
            patch.object(database, "get_connection", _get_connection), \
            patch.object(base, "init_pool", _noop), \
            patch.object(base, "close_pool", _noop):
        # Startup-owned extension schemas are not part of create_postgres_schema.
        from app.db import mobile_tool_identity
        mobile_tool_identity.init_schema()
        # Seed a "default" profile so tests can reference it (unless the test
        # asked for an unseeded database via ``bare_db``).
        if "bare_db" in request.fixturenames:
            yield
            return
        try:
            database.create_profile(
                profile_id="default",
                name="Default Profile",
                description=None,
                config={"model": "claude-sonnet-4-20250514"},
            )
        except Exception:
            pass  # May already exist
        yield


@pytest.fixture(scope="function")
def mock_db(_raw_sqlite: sqlite3.Connection, _auto_db_shim) -> sqlite3.Connection:
    """The test SQLite connection, with the app DB layer already routed to it.

    Depending on ``_auto_db_shim`` (autouse) documents the coupling; the patch
    is active for the whole test regardless.
    """
    return _raw_sqlite


@pytest.fixture
def session_factory(_auto_db_shim):
    """Persist an explicit session before exercising its turns or event log.

    Resolve the sessions module at call time so file-local database routing is
    already installed. This is opt-in setup, never an append-time auto-create:
    deleting the row must still make later event writes fail.
    """
    from tests.shared_fixtures import seed_session

    return seed_session


@pytest.fixture(scope="function")
def bare_db(_raw_sqlite: sqlite3.Connection, _auto_db_shim) -> sqlite3.Connection:
    """Like ``mock_db`` but without the seeded "default" profile.

    For tests that count or list every row of a table (``get_all_profiles``
    and similar) and so must start from an empty database.
    """
    return _raw_sqlite


# =============================================================================
# FastAPI Test Client
# =============================================================================

@pytest.fixture(scope="function")
def client(mock_db, _api_unit_credentials):
    """
    Create a FastAPI TestClient with mocked database.

    Usage:
        def test_endpoint(client):
            response = client.get("/api/v1/health")
            assert response.status_code == 200
    """
    from fastapi.testclient import TestClient
    from app.main import app
    from app.core.automation_manager import automation_manager

    # Prevent scheduler shutdown errors during test teardown
    automation_manager._scheduler = None
    automation_manager._initialized = False

    with TestClient(app) as test_client:
        yield test_client


def _mock_require_auth():
    """Mock require_auth dependency that returns a valid session token."""
    return "test-session-token"


def _mock_require_admin():
    """Mock require_admin dependency that returns None (passes admin check)."""
    return None


@pytest.fixture(scope="function")
def authenticated_client(mock_db, _api_unit_credentials):
    """
    Create an authenticated test client with FastAPI dependency overrides.

    This properly overrides the authentication dependencies at the FastAPI level
    so that all protected endpoints accept requests without real authentication.

    Usage:
        def test_protected_endpoint(authenticated_client):
            response = authenticated_client.get("/api/v1/sessions")
            assert response.status_code == 200
    """
    from fastapi.testclient import TestClient
    from app.main import app
    from app.api.auth import require_auth, require_admin
    from app.core.automation_manager import automation_manager

    # Prevent scheduler shutdown errors during test teardown
    automation_manager._scheduler = None
    automation_manager._initialized = False

    # Override the dependencies at the FastAPI app level
    app.dependency_overrides[require_auth] = _mock_require_auth
    app.dependency_overrides[require_admin] = _mock_require_admin

    with TestClient(app) as test_client:
        yield test_client

    # Clean up the overrides after the test
    app.dependency_overrides.pop(require_auth, None)
    app.dependency_overrides.pop(require_admin, None)


# =============================================================================
# Temporary Directory Fixtures
# =============================================================================

@pytest.fixture(scope="function")
def temp_dir() -> Generator[Path, None, None]:
    """
    Create a temporary directory for file operations.

    Automatically cleaned up after the test.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir)


# =============================================================================
# Environment Fixtures
# =============================================================================

@pytest.fixture(autouse=True)
def _isolate_test_git_discovery(monkeypatch, tmp_path):
    """A temp folder is never a checkout of the real repo above --basetemp.

    Tests create their own repositories beneath this boundary when needed.
    Preserve any caller-supplied ceilings as well.
    """
    ceilings = [os.environ.get('GIT_CEILING_DIRECTORIES', ''), str(tmp_path.parent)]
    monkeypatch.setenv('GIT_CEILING_DIRECTORIES', os.pathsep.join(filter(None, ceilings)))


@pytest.fixture(autouse=True)
def _isolate_credential_state(monkeypatch, tmp_path):
    """Keep per-database process keys and durable files out of other tests/users.

    Custody-specific tests still call the real initializer and can override this
    private location. Legacy/rekey tests start without an adopted-key marker.
    """
    from app.core import encryption, credential_keys

    monkeypatch.setattr(encryption, '_encryption_key', None)
    monkeypatch.setattr(encryption, '_key_salt', None)
    monkeypatch.setattr(encryption, '_credential_status', {'ready': False, 'state': 'unavailable'})
    monkeypatch.setattr(credential_keys, 'settings', SimpleNamespace(effective_data_dir=tmp_path / 'credential-data'))


@pytest.fixture
def _api_unit_credentials(monkeypatch, _isolate_credential_state):
    """Ordinary API tests exercise real crypto without invoking OS key custody.

    These clients override authentication and use a per-test SQLite database;
    initialize only an ephemeral test key, not durable migration metadata or
    the developer's provider-file seed. Dedicated custody/startup tests and the
    actual first-run integration tests use the real startup path separately.
    Keeping legacy helpers real lets rekey fixtures choose their own test key.
    """
    from app.core import encryption, startup

    monkeypatch.setattr(encryption, '_encryption_key', encryption.Fernet.generate_key())
    monkeypatch.setattr(encryption, '_credential_status', {'ready': True, 'state': 'ready'})
    monkeypatch.setattr(startup, 'init_encryption_and_sessions', lambda: None)


@pytest.fixture(autouse=True)
def _no_gh_in_owner_detection(monkeypatch):
    """Assistant owner detection never shells out to the developer's gh.

    Owner introduction detection can query GitHub for the default author;
    tests that exercise the GitHub login patch this back themselves.
    """
    from app.core import owner_introduction

    monkeypatch.setattr(owner_introduction, "github_login", lambda unknown=None: None)


@pytest.fixture(autouse=True)
def reset_environment():
    """
    Reset environment variables after each test.
    """
    original_env = os.environ.copy()
    yield
    os.environ.clear()
    os.environ.update(original_env)


@pytest.fixture(autouse=True)
def isolate_fluid_skills_dir(monkeypatch, tmp_path):
    """Keep fluid's skill store out of the real user data directory.

    Code-mode + the continual harness are ON by default, so every native
    HarnessAdapter.connect() builds a ``SkillStore`` — which mkdirs its root and
    appends to ``journal.jsonl`` immediately. Unpinned, that root resolves to
    ``settings.effective_data_dir/fluid/skills`` (i.e. the live ~/.ai-shuffle),
    so merely running tests would pollute real user data. Point it at tmp_path;
    monkeypatch restores the original value after each test.

    Prose skills replicate from ``~/.fluid/skills``; they follow the pinned
    root to a sibling folder, so the network harness gets one per worker and
    no test publishes (or deletes) the developer's real skills.
    """
    from pathlib import Path
    from app.core import fluid_memory
    from app.core.config import settings

    monkeypatch.setattr(settings, "fluid_skills_dir", str(tmp_path / "fluid-skills"))
    monkeypatch.setattr(fluid_memory, "prose_skills_root",
                        lambda: Path(settings.fluid_skills_dir).parent / "prose-skills")
    yield


@pytest.fixture(autouse=True)
def isolate_fluid_plugin_home(monkeypatch, tmp_path):
    """Keep the plugin store (``~/.fluid/plugins``) out of the real user home.

    ``_get_fluid_dir`` names ``/home/appuser/.fluid`` in Docker mode whatever
    HOME says, so a run on a worker would read the worker's own installed and
    authored plugins (the network memory tests saw its drafts) and could write
    there. Every module that resolves the plugin home gets one under tmp_path,
    and the per-process service cache starts empty so no test is served a
    service built for another home.
    """
    from app.core import connector_packages, plugin_models, plugin_service

    home = tmp_path / "fluid-home"
    for module in (plugin_models, plugin_service, connector_packages):
        monkeypatch.setattr(module, "_get_fluid_dir", lambda: home)
    monkeypatch.setattr(plugin_service, "_plugin_services", {})
    yield


@pytest.fixture(autouse=True)
def isolate_fluid_projects_dir(monkeypatch, tmp_path):
    """Keep the native-leg project-memory root out of the real ~/.fluid.

    Ruling MEM1 puts a native session's memory under
    ``<fluid_projects_dir>/<slug>/memory``, defaulting to ~/.fluid/projects.
    Anything that builds options or reconciles memory would otherwise resolve
    (and, on reconcile, create) a dir in the developer's own home. Point it at
    tmp_path; monkeypatch restores the original value after each test.
    """
    from app.core.config import settings

    monkeypatch.setattr(settings, "fluid_projects_dir", str(tmp_path / "fluid-projects"))
    yield


@pytest.fixture(autouse=True)
def live_hub_verdicts(monkeypatch):
    """Ask the hub on every check unless a test opts into the verdict cache.

    ``account_hub.require_active`` remembers positive hub verdicts for a TTL
    and honors them through hub outages. Existing tests flip the mocked hub
    answer mid-test and expect the next request to see it, so the cache and
    grace are zeroed here and the memory is cleared between tests. Cache
    tests set the two settings themselves.
    """
    try:
        from app.core import account_hub
        from app.core.config import settings
        account_hub.reset_verification_cache()
        monkeypatch.setattr(type(settings), 'mobile_account_hub_verify_ttl_seconds', property(lambda self, value=0.0: value))
        monkeypatch.setattr(type(settings), 'mobile_account_hub_grace_seconds', property(lambda self, value=0.0: value))
    except Exception:
        pass
    yield


@pytest.fixture(autouse=True)
def _no_host_memory_admission_floor(monkeypatch):
    """Admission must not depend on how much RAM the test host has free.

    ``SessionPool.admission_check`` reads real host MemAvailable against
    ``sdk_admission_min_available_mb``; under ``-n 4`` on a small machine the
    other workers push it below the floor and real turns get refused. Tests
    that exercise the floor set their own value.
    """
    from app.core.config import settings

    monkeypatch.setattr(settings, "sdk_admission_min_available_mb", 0)


@pytest.fixture(autouse=True)
def _no_app_error_log_handler(_auto_db_shim, monkeypatch, request):
    """Discard lifespan-owned DB logging before another test borrows the root.

    Keep DB/mocking fixtures alive until any in-flight emit finishes. Production
    close deliberately returns after 2s even if the listener is still alive;
    that shutdown policy cannot authorize running another test in this process.
    """
    yield
    error_logging = sys.modules.get("app.core.error_log_handler")
    handler = getattr(error_logging, "_handler", None)
    if handler is None:
        return  # No installed listener: no joins, timers, or extra imports.

    listener = handler.listener
    thread = listener._thread  # close() clears this even when its join times out.
    listener.handlers = ()  # Discard backlog, including a full queue, not DB writes.
    cleanup_completed = False
    try:
        error_logging.uninstall_error_log_handler()
        if thread is not None and thread.is_alive():
            # CI observed a 91s DB hold in this listener. Allow the full 120s
            # per-test CI timeout after production's 2s join, not another 0.1s.
            # join returns as soon as the thread stops; finished threads skip it.
            thread.join(timeout=120)
        cleanup_completed = True
    finally:
        if thread is not None and (not cleanup_completed or thread.is_alive()):
            # An interrupted wait (including pytest-timeout) must also fail closed.
            # Detaching targets cannot stop emit() already inside a target. It
            # may resolve record_error (or a DB mock) only AFTER its current wait.
            # pytest.fail/exit would continue teardown, potentially hanging on
            # that thread's DB lock; terminate only this contaminated test process.
            try:
                capture = request.config.pluginmanager.getplugin("capturemanager")
                if capture is not None:
                    capture.suspend(in_=True)
                os.write(2, (f"\nERROR {request.node.nodeid}: app error-log listener still alive "
                             "after bounded teardown; refusing to run another test\n").encode())
            finally:
                os._exit(int(pytest.ExitCode.TESTS_FAILED))


@pytest.fixture(autouse=True)
def reset_shutdown_flag():
    """Clear ``startup.is_shutting_down`` before each test.

    The flag is process-lifetime by design (set in ``shutdown_services`` and
    never cleared — a real process exits). But every TestClient-based fixture
    enters the FastAPI lifespan, whose teardown runs ``shutdown_services`` and
    latches the flag — poisoning every LATER test's unpark-delivery /
    kill-attribution paths (they would all read "shutting down"). Reset BEFORE
    each test so leakage from a prior test's lifespan teardown never crosses.
    """
    try:
        import app.core.startup as _startup
        _startup.is_shutting_down = False
    except Exception:
        pass
    try:
        from app.core import restart_fence as _restart_fence
        _restart_fence._reset_for_tests()
    except Exception:
        pass
    yield


@pytest.fixture(autouse=True)
def reset_worktree_fetch_cache():
    """Clear the cross-device rebind fetch de-dup cache between tests.

    ``worktree_manager`` caches recent ``git fetch`` calls (keyed by clone dir) so
    a fetch primed at adopt time isn't repeated on the send hot path. That module
    -level state would otherwise leak across tests — e.g. a fetch primed for a
    fixed path like ``/local/clone`` in one test would make a later test's
    ``fetch.assert_called_once()`` see zero calls. Reset before each test.
    """
    try:
        from app.core.worktree_manager import reset_fetch_cache
        reset_fetch_cache()
    except Exception:
        pass
    yield


@pytest.fixture(autouse=True)
def prevent_real_mcp_tool_discovery():
    """
    Guard against tests spawning real MCP servers for tool discovery.

    ``app.core.tool_catalog`` enumerates every configured MCP server by actually
    connecting to it and calling ``tools/list`` (pencil, Gmail, Drive, browser,
    ...). Running that during the test suite — especially across parallel
    sessions — can exhaust system memory and freeze the machine.

    Default every test to "no MCP server answers": the in-process groups
    (harness / app / ai / computer_use / app_config) are still built for real,
    which is what the surface tests assert on. Tests that need a specific MCP
    catalog patch ``_list_mcp_tools`` themselves; the inner patch transparently
    overrides this guard.

    (This replaced a guard against ``app.api.system.discover_tools_from_cli``,
    which ruling T1 deleted along with the rest of the CLI-shelling inventory.)
    """
    try:
        import app.core.tool_catalog as catalog_mod
    except Exception:
        # If the module can't be imported, there's nothing to guard.
        yield
        return

    catalog_mod.clear_mcp_cache()
    with patch.object(
        catalog_mod, "_list_mcp_tools", new=AsyncMock(return_value=[])
    ):
        yield
    catalog_mod.clear_mcp_cache()


@pytest.fixture(autouse=True)
def _idempotent_scheduler_shutdown():
    """Make APScheduler's ``shutdown()`` idempotent for the whole test suite.

    ``automation_manager`` is a process-wide singleton whose ``AsyncIOScheduler``
    is started and stopped by the app lifespan. Every ``TestClient(app)`` context
    (including the many inline ones in tests that don't use the ``client``
    fixture) runs that lifespan, so a second context — or a second lifespan in a
    single test — calls ``shutdown()`` on an already-stopped scheduler, which
    raises ``SchedulerNotRunningError`` from the ``with TestClient(...)`` __exit__
    and fails the test even though its assertions passed. Swallow only that
    specific already-stopped signal so the context manager exits cleanly; real
    shutdown behaviour is otherwise unchanged.
    """
    from apscheduler.schedulers import SchedulerNotRunningError
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    real_shutdown = AsyncIOScheduler.shutdown

    def safe_shutdown(self, *args, **kwargs):
        try:
            return real_shutdown(self, *args, **kwargs)
        except SchedulerNotRunningError:
            return None

    with patch.object(AsyncIOScheduler, "shutdown", safe_shutdown):
        yield


@pytest.fixture(autouse=True)
def reset_global_stores():
    """
    Reset process-wide singleton stores after every test.

    ``task_registry``, ``permission_handler`` and the ``session_pool`` are
    module-level singletons. Any test that drives a real app endpoint populates
    them with per-session state, and nothing empties them between tests. Across
    the full suite this grows monotonically, ballooning RSS until the machine
    freezes. Clear them in teardown so each test starts clean.
    """
    yield
    try:
        from app.core.task_registry import task_registry
        task_registry.reset_all()
    except Exception:
        pass
    try:
        # Durable task-snapshot writer (Phase 1): drop queued snapshots and the
        # consumer task so nothing leaks across per-test event loops.
        from app.core import task_persistence
        task_persistence.reset()
    except Exception:
        pass
    try:
        from app.core.permission_handler import permission_handler
        permission_handler.reset_all()
    except Exception:
        pass
    try:
        import app.core.session_pool as session_pool_mod
        # Drop the pooled SDK clients; a fresh pool is lazily created on next use.
        session_pool_mod._session_pool = None
    except Exception:
        pass


@pytest.fixture
def mock_encryption():
    """
    Mock encryption/decryption for credential tests.
    """
    with patch("app.core.encryption.encrypt_value") as mock_encrypt:
        with patch("app.core.encryption.decrypt_value") as mock_decrypt:
            with patch("app.core.encryption.is_encryption_ready") as mock_ready:
                mock_ready.return_value = True
                mock_encrypt.side_effect = lambda x: f"encrypted:{x}"
                mock_decrypt.side_effect = lambda x: x.replace("encrypted:", "")

                yield {
                    "encrypt": mock_encrypt,
                    "decrypt": mock_decrypt,
                    "is_ready": mock_ready
                }


@pytest.fixture
def artifacts_dir(tmp_path, monkeypatch):
    """Point ``artifact_store.ARTIFACTS_DIR`` at a per-test directory."""
    from app.core import artifact_store

    d = tmp_path / "artifacts"
    monkeypatch.setattr(artifact_store, "ARTIFACTS_DIR", d)
    return d


@pytest.fixture
def loop_thread():
    """The thread the test's event loop runs on — every DB call must land
    somewhere else (used by the ``*_offload`` tests)."""
    import threading

    return threading.get_ident()


# ---------------------------------------------------------------------------
# turn_manager async twins
# ---------------------------------------------------------------------------

def async_twin(sync_double):
    """Adapt a sync test double to stand in for a ``turn_manager`` async twin.

    ``turn_manager`` exposes ``submit``/``submit_async`` and
    ``interrupt``/``interrupt_async``. The async twins are not
    ``to_thread(submit)`` — they offload only the DB half and fire the
    scheduler kick / interrupt executor back on the caller's loop, because
    those need a running loop and are silently dropped from a worker thread.

    Production async callers therefore go through the ``*_async`` name, so a
    test that patches only the sync name stops capturing entirely. Pair every
    sync patch with this wrapper so both seams record into the same double and
    existing ``call_args`` assertions keep working.
    """
    async def _twin(*args, **kwargs):
        return sync_double(*args, **kwargs)

    return _twin


# ─── Machine-sized slots for ``pytest -n`` runs ────────────────────────────
# Shared hosts need bounded parallelism, not unconditional serialization.
# Each controller reserves one of the CPU/RAM-sized machine-wide file locks
# and uses at most two workers; see tests/_xdist_gate.py. Override capacity
# with AI_SHUFFLE_PYTEST_SLOTS. Off on CI, without -n, and with
# AI_SHUFFLE_PYTEST_GATE=0.

def pytest_configure(config):
    from tests import _xdist_gate

    _xdist_gate.configure(config)


def pytest_unconfigure(config):
    from tests import _xdist_gate

    _xdist_gate.unconfigure(config)


# ─── Conftest fixtures on a re-collected directory ─────────────────────────
# A mixed command line can make pytest collect one folder twice; the second
# node would not see that folder's conftest fixtures. See
# tests/_directory_fixtures.py.

from tests._directory_fixtures import pytest_make_collect_report  # noqa: F401

"""A slow options-build phase names its parts: its own steps, then the blocking
work it waited on (repository checkout lock, Git subprocesses, database pool).

The ``cwd`` phase took up to 22 s in the field with no way to tell a lock wait
from slow Git. These pin the meter on the real lock, Git runner and pool.
"""

from __future__ import annotations

import subprocess
import threading
import time

import psycopg2
import psycopg2.extensions
import psycopg2.pool
import pytest

from app.core import startup_timing
from app.core.query_options import OptionsBuildTiming


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_slow_phase_names_its_steps_and_the_work_it_waited_on():
    clock, meter = _Clock(), {}
    timing = OptionsBuildTiming(clock=clock, meter=meter)

    clock.now = 0.010
    timing.mark("session_row")
    clock.now = 0.012
    timing.mark_part("rescue")
    meter.update({"lock_wait": 2950.0, "lock_wait_n": 2.0, "git": 30.0, "git_n": 4.0})
    clock.now = 3.012
    timing.mark_part("resolve")
    timing.mark("cwd")
    meter.update({"git": 31.0, "git_n": 5.0})
    clock.now = 3.020
    timing.mark("lane")

    assert timing.summary() == "session_row:10.0,cwd:3002.0,lane:8.0"
    # Steps first, then the metered work; work done in a later phase is not
    # charged to cwd, and fast phases add nothing.
    assert timing.slow_parts() == (
        "cwd[rescue:2.0,resolve:3000.0,lock_wait:2950.0,lock_wait_n:2,git:30.0,git_n:4]"
    )
    assert timing.parts["lane"] == {"git": 1.0, "git_n": 1.0}


def test_fast_build_adds_no_parts_field():
    clock = _Clock()
    timing = OptionsBuildTiming(clock=clock, meter={"git": 5.0, "git_n": 1.0})
    clock.now = 0.2
    timing.mark_part("resolve")
    timing.mark("cwd")
    assert timing.slow_parts() == ""


def test_record_work_counts_only_inside_a_meter():
    startup_timing.record_work("git", 1.0)  # no meter: dropped
    with startup_timing.metered_work() as meter:
        startup_timing.record_work("git", 0.25)
        startup_timing.record_work("git", 0.5)
    startup_timing.record_work("git", 1.0)
    assert meter == {"git": 750.0, "git_n": 2.0}


def test_contended_repository_lock_is_metered_as_lock_wait(tmp_path):
    from app.core.git_worktree_ops import repo_worktree_lock

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    lock = repo_worktree_lock(str(tmp_path))
    held, release = threading.Event(), threading.Event()

    def holder():
        with lock:
            held.set()
            release.wait(5)

    thread = threading.Thread(target=holder)
    thread.start()
    assert held.wait(5)
    threading.Timer(0.3, release.set).start()
    with startup_timing.metered_work() as meter:
        with lock:
            with lock:  # reentrant: part of the same critical section, not a wait
                pass
    thread.join(5)

    assert meter["lock_wait_n"] == 1
    assert meter["lock_wait"] >= 250


def test_git_subprocess_time_is_metered(tmp_path):
    from app.core.git_service import git_service

    with startup_timing.metered_work() as meter:
        git_service._run_git(str(tmp_path), ["--version"], timeout=10)
        git_service._run_git(str(tmp_path), ["--version"], timeout=10)
    assert meter["git_n"] == 2
    assert meter["git"] > 0


def test_checkout_transfer_git_runner_is_metered(tmp_path):
    # fetch_base() and the origin-default lookup run through this runner while
    # the options build rescues a queued checkout.
    from app.core import checkout_transfer

    with startup_timing.metered_work() as meter:
        result = checkout_transfer._run(str(tmp_path), "--version", timeout=10)
    assert result.returncode == 0
    assert meter["git_n"] == 1
    assert meter["git"] > 0


class _Conn:
    def __init__(self):
        self.closed = False
        self.info = self
        self.transaction_status = psycopg2.extensions.TRANSACTION_STATUS_IDLE
        self.autocommit = False

    def rollback(self):
        pass

    def close(self):
        self.closed = True


def test_database_pool_queue_wait_is_metered(monkeypatch):
    import app.db.base as base

    monkeypatch.setattr(psycopg2, "connect", lambda *args, **kwargs: _Conn())
    pool = base._RetainingThreadedConnectionPool(1, 1)
    wait_token = base._pool_acquire_wait.set(5.0)
    held, release = threading.Event(), threading.Event()

    def holder():
        # _acquire admits; the caller returns the connection (get_connection).
        with pool._acquire() as conn:
            held.set()
            release.wait(5)
            pool.putconn(conn)

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert held.wait(5)
        threading.Timer(0.3, release.set).start()
        with startup_timing.metered_work() as meter:
            started = time.monotonic()
            with pool._acquire() as conn:
                waited = time.monotonic() - started
                # Only the queue wait counts, not the time the connection is used.
                time.sleep(0.05)
                pool.putconn(conn)
        thread.join(5)
    finally:
        base._pool_acquire_wait.reset(wait_token)
        release.set()
        pool.closeall()

    assert meter["db_wait_n"] == 1
    assert 250 <= meter["db_wait"] <= waited * 1000 + 1


def test_opening_a_connection_is_not_metered_as_db_wait(monkeypatch):
    import app.db.base as base

    slow = threading.Event()

    def connect(*args, **kwargs):
        if slow.is_set():
            time.sleep(0.3)
        return _Conn()

    monkeypatch.setattr(psycopg2, "connect", connect)
    pool = base._RetainingThreadedConnectionPool(1, 2)
    try:
        # Admission ends with the block (get_connection keeps the connection).
        with pool._acquire() as first:  # takes the idle pooled connection
            pass
        slow.set()
        with startup_timing.metered_work() as meter:
            started = time.monotonic()
            with pool._acquire() as second:  # room left: opens one, no queue
                pass
            assert time.monotonic() - started >= 0.25
        pool.putconn(second)
        pool.putconn(first)
    finally:
        pool.closeall()

    assert "db_wait" not in meter


def test_timed_out_queue_wait_is_metered_as_db_wait(monkeypatch):
    import app.db.base as base

    monkeypatch.setattr(psycopg2, "connect", lambda *args, **kwargs: _Conn())
    pool = base._RetainingThreadedConnectionPool(1, 1)
    held, release = threading.Event(), threading.Event()

    def holder():
        with pool._acquire() as conn:
            held.set()
            release.wait(5)
            pool.putconn(conn)

    thread = threading.Thread(target=holder)
    thread.start()
    wait_token = base._pool_acquire_wait.set(0.3)
    try:
        assert held.wait(5)
        with startup_timing.metered_work() as meter:
            with pytest.raises(psycopg2.pool.PoolError):
                with pool._acquire():
                    pass
    finally:
        base._pool_acquire_wait.reset(wait_token)
        release.set()
        thread.join(5)
        pool.closeall()

    assert meter["db_wait_n"] == 1
    assert meter["db_wait"] >= 250


def test_fallback_checkout_claim_is_charged_to_rescue_not_reattach(tmp_path, monkeypatch):
    # The first resolve misses, the fallback claims and materializes a queued
    # checkout, then resolution is retried.
    from unittest.mock import patch

    from app.core import project_resolver, query_options as qo
    from tests.core.helpers import query_profile

    checkout = tmp_path / "feature"
    checkout.mkdir()
    session = {"id": "ses-1", "project_v2_id": "pv2-1", "branch": "feat/x"}
    resolved = iter([None, str(checkout)])

    def claim(project_v2, branch):
        time.sleep(0.6)
        return True

    monkeypatch.setattr(project_resolver, "reattach_own_detached_checkout", lambda row: False)
    monkeypatch.setattr(project_resolver, "resolve_cwd",
                        lambda row, *, raise_add_errors=False: next(resolved))
    monkeypatch.setattr(project_resolver, "resolve_project_v2",
                        lambda row: {"id": "pv2-1", "name": "repo"})
    monkeypatch.setattr(qo, "_rescue_pending_checkout", lambda row: None)
    monkeypatch.setattr(qo, "own_new_branch_refusal", lambda row: None)
    monkeypatch.setattr(qo, "_claim_and_run_pending_checkout", claim)
    with patch.object(qo, "get_security_instructions", return_value=""), patch.object(
        qo.database, "get_session", return_value=session
    ), qo.time_options_build() as timing:
        opts, _ = qo.build_options_from_profile(profile=query_profile(), session_id="ses-1")

    assert str(opts.cwd) == str(checkout)
    parts = timing.parts["cwd"]
    assert parts["rescue"] >= 550
    assert parts["reattach"] < 300


def test_cwd_resolution_is_split_into_reattach_and_resolve(monkeypatch):
    from app.core import project_resolver, query_options

    def slow_resolve(session_row, *, raise_add_errors=False):
        startup_timing.record_work("lock_wait", 0.6)
        time.sleep(0.6)
        return "/checkouts/feature"

    monkeypatch.setattr(project_resolver, "reattach_own_detached_checkout", lambda row: False)
    monkeypatch.setattr(project_resolver, "resolve_cwd", slow_resolve)
    with query_options.time_options_build() as timing:
        assert query_options._resolve_checkout_for_options({"id": "s1"}) == "/checkouts/feature"
        query_options._build_phase("cwd")

    parts = timing.parts["cwd"]
    assert list(parts) == ["reattach", "resolve", "lock_wait", "lock_wait_n"]
    assert parts["resolve"] >= 550
    assert timing.slow_parts().startswith("cwd[reattach:")

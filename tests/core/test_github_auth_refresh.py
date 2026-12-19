"""The prompt's gh signal never puts `gh auth status` in front of a turn.

Field receipts: scheduled watch turns arrive more than five minutes apart,
so every one missed the TTL and spent 0.7-1.4 s of its options build in the
`stamps` phase waiting for `gh auth status`. Ratchet: with a cached answer,
the turn's own thread runs zero probes, whatever the cache's age.
"""
from __future__ import annotations

import threading

import pytest

from app.core import auth


class _Probe:
    """A gh probe that records which thread ran it and can be held open."""

    def __init__(self, value: bool = True):
        self.value = value
        self.threads: list[str] = []
        self.release = threading.Event()
        self.release.set()
        self.entered = threading.Event()

    def __call__(self) -> bool:
        self.threads.append(threading.current_thread().name)
        self.entered.set()
        assert self.release.wait(5)
        return self.value


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.delenv(auth.GITHUB_AUTH_BACKGROUND_ENV, raising=False)
    auth.reset_github_auth_cache()
    yield
    auth.wait_for_github_auth_refresh(5)
    auth.reset_github_auth_cache()


def _age_cache(monkeypatch, value: bool, age: float) -> None:
    auth.set_github_auth_cached(value)
    cached_value, stamp = auth._github_auth_cache
    monkeypatch.setattr(auth, "_github_auth_cache", (cached_value, stamp - age))


def test_stale_answer_is_served_and_refreshed_off_the_turn_thread(monkeypatch):
    probe = _Probe(value=False)
    _age_cache(monkeypatch, True, auth._GITHUB_AUTH_TTL_SECONDS + 1)
    me = threading.current_thread().name

    assert auth.is_github_authenticated_cached(probe, stale_ok=True) is True
    assert auth.wait_for_github_auth_refresh(5)
    assert probe.threads and me not in probe.threads
    # The refresh landed: the next turn sees the new answer, with no probe.
    assert auth.is_github_authenticated_cached(probe, stale_ok=True) is False
    assert len(probe.threads) == 1


def test_refreshes_are_single_flight(monkeypatch):
    probe = _Probe()
    probe.release.clear()
    _age_cache(monkeypatch, False, auth._GITHUB_AUTH_NEGATIVE_TTL_SECONDS + 1)
    for _ in range(3):
        assert auth.is_github_authenticated_cached(probe, stale_ok=True) is False
        auth.prefetch_github_auth(probe)
    assert probe.entered.wait(5)
    probe.release.set()
    assert auth.wait_for_github_auth_refresh(5)
    assert len(probe.threads) == 1


def test_cold_cache_waits_for_the_prefetch_instead_of_probing_again():
    probe = _Probe(value=True)
    probe.release.clear()
    auth.prefetch_github_auth(probe)  # turn entry
    assert probe.entered.wait(5)
    threading.Timer(0.05, probe.release.set).start()
    assert auth.is_github_authenticated_cached(probe, stale_ok=True) is True
    assert len(probe.threads) == 1


def test_a_login_during_a_refresh_wins(monkeypatch):
    probe = _Probe(value=False)
    probe.release.clear()
    _age_cache(monkeypatch, False, auth._GITHUB_AUTH_NEGATIVE_TTL_SECONDS + 1)
    auth.is_github_authenticated_cached(probe, stale_ok=True)
    assert probe.entered.wait(5)
    auth.set_github_auth_cached(True)  # the login endpoint, first-hand
    probe.release.set()
    assert auth.wait_for_github_auth_refresh(5)
    assert auth.is_github_authenticated_cached(probe, stale_ok=True) is True
    assert len(probe.threads) == 1


def test_callers_without_stale_ok_keep_the_blocking_read(monkeypatch):
    probe = _Probe(value=False)
    _age_cache(monkeypatch, True, auth._GITHUB_AUTH_TTL_SECONDS + 1)
    assert auth.is_github_authenticated_cached(probe) is False
    assert probe.threads == [threading.current_thread().name]


def test_the_options_build_starts_both_prewarms_without_waiting(monkeypatch):
    from app.core import environment, query_options

    started = threading.Event()
    calls = []
    monkeypatch.setattr(environment, "pytest_probe_pending", lambda: True)
    monkeypatch.setattr(environment, "prewarm_pytest_probe", lambda: (calls.append("pytest"), started.set()))
    monkeypatch.setattr(auth, "prefetch_github_auth", lambda: calls.append("gh"))
    query_options._start_turn_prewarms()
    assert started.wait(5)
    assert sorted(calls) == ["gh", "pytest"]

    calls.clear()
    monkeypatch.setattr(environment, "pytest_probe_pending", lambda: False)
    monkeypatch.setattr(auth, "prefetch_github_auth", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    query_options._start_turn_prewarms()  # never raises
    assert calls == []


def test_kill_switch_restores_the_blocking_read(monkeypatch):
    monkeypatch.setenv(auth.GITHUB_AUTH_BACKGROUND_ENV, "0")
    probe = _Probe(value=False)
    auth.prefetch_github_auth(probe)
    assert probe.threads == []
    _age_cache(monkeypatch, True, auth._GITHUB_AUTH_TTL_SECONDS + 1)
    assert auth.is_github_authenticated_cached(probe, stale_ok=True) is False
    assert probe.threads == [threading.current_thread().name]

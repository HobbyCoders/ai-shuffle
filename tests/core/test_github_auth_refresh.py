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


def _age_cache(value: bool, age: float) -> None:
    """Seed an answer ``age`` seconds old. Plain assignment, not monkeypatch:
    the fixture's final reset must be the last word on the cache."""
    auth.set_github_auth_cached(value)
    auth._github_auth_cache = (value, auth._github_auth_cache[1] - age)


def test_stale_answer_is_served_and_refreshed_off_the_turn_thread():
    probe = _Probe(value=False)
    _age_cache(True, auth._GITHUB_AUTH_TTL_SECONDS + 1)
    me = threading.current_thread().name

    assert auth.is_github_authenticated_cached(probe, stale_ok=True) is True
    assert auth.wait_for_github_auth_refresh(5)
    assert probe.threads and me not in probe.threads
    # The refresh landed: the next turn sees the new answer, with no probe.
    assert auth.is_github_authenticated_cached(probe, stale_ok=True) is False
    assert len(probe.threads) == 1


def test_an_expired_false_waits_for_the_probe():
    """A sign-in outside the app must reach a new chat's first prompt: an
    expired "not connected" is never served, it waits for the cheap probe."""
    probe = _Probe(value=True)
    probe.release.clear()
    _age_cache(False, auth._GITHUB_AUTH_NEGATIVE_TTL_SECONDS + 1)
    threading.Timer(0.05, probe.release.set).start()
    assert auth.is_github_authenticated_cached(probe, stale_ok=True) is True
    assert len(probe.threads) == 1  # one refresh, joined, not a second probe


def test_refreshes_are_single_flight():
    probe = _Probe()
    probe.release.clear()
    _age_cache(True, auth._GITHUB_AUTH_TTL_SECONDS + 1)
    for _ in range(3):
        assert auth.is_github_authenticated_cached(probe, stale_ok=True) is True
        auth.prefetch_github_auth(probe)
    assert probe.entered.wait(5)
    probe.release.set()
    assert auth.wait_for_github_auth_refresh(5)
    assert len(probe.threads) == 1


def test_a_joined_caller_probes_itself_when_a_reset_refuses_the_refresh():
    """A failed sign-in in settings resets the cache while a new chat waits on
    a probe that saw True: the refused answer must not read as signed out."""
    probe = _Probe(value=True)
    probe.release.clear()
    result = []
    caller = threading.Thread(
        target=lambda: result.append(auth.is_github_authenticated_cached(probe, stale_ok=True)),
        name="new-chat")
    caller.start()
    assert probe.entered.wait(5)
    auth.reset_github_auth_cache()
    probe.release.set()
    caller.join(5)
    assert result == [True]
    assert probe.threads == ["gh-auth-refresh", "new-chat"]  # one probe of its own


def test_a_refresh_that_cannot_start_never_strands_its_waiters(monkeypatch):
    """No threads left during the turn-entry prefetch (whose error the options
    builder swallows): later misses must not wait 12 s on a dead flight."""
    import contextlib
    import time

    start = threading.Thread.start
    failures = []

    def start_once_failing(self):
        if self.name == "gh-auth-refresh" and not failures:
            failures.append(self.name)
            raise RuntimeError("can't start new thread")
        return start(self)

    monkeypatch.setattr(threading.Thread, "start", start_once_failing)
    probe = _Probe(value=True)
    with contextlib.suppress(RuntimeError):
        auth.prefetch_github_auth(probe)
    assert failures
    began = time.monotonic()
    assert auth.is_github_authenticated_cached(probe, stale_ok=True) is True
    assert time.monotonic() - began < 2
    assert probe.threads == ["gh-auth-refresh"]  # threads are back: a real refresh ran


def test_a_late_background_refresh_never_overwrites_a_newer_blocking_answer():
    """The prefetch stalls on gh; a blocking reader observes True meanwhile;
    the stalled probe then fails and returns False. The newer answer stays."""
    stalled = _Probe(value=False)
    stalled.release.clear()
    auth.prefetch_github_auth(stalled)
    assert stalled.entered.wait(5)
    assert auth.is_github_authenticated_cached(_Probe(value=True)) is True
    stalled.release.set()
    assert auth.wait_for_github_auth_refresh(5)
    assert auth._github_auth_cache[0] is True
    assert auth.is_github_authenticated_cached(_Probe(value=False), stale_ok=True) is True


def test_cold_cache_waits_for_the_prefetch_instead_of_probing_again():
    probe = _Probe(value=True)
    probe.release.clear()
    auth.prefetch_github_auth(probe)  # turn entry
    assert probe.entered.wait(5)
    threading.Timer(0.05, probe.release.set).start()
    assert auth.is_github_authenticated_cached(probe, stale_ok=True) is True
    assert len(probe.threads) == 1


def test_a_logout_during_a_refresh_wins():
    probe = _Probe(value=True)
    probe.release.clear()
    _age_cache(True, auth._GITHUB_AUTH_TTL_SECONDS + 1)
    assert auth.is_github_authenticated_cached(probe, stale_ok=True) is True
    assert probe.entered.wait(5)
    auth.set_github_auth_cached(False)  # the logout endpoint, first-hand
    probe.release.set()
    assert auth.wait_for_github_auth_refresh(5)
    assert auth.is_github_authenticated_cached(probe, stale_ok=True) is False
    assert len(probe.threads) == 1


def _build_options_counting_probes(monkeypatch, *, hold_background=False):
    """Build options for real with a counting gh probe. ``hold_background``
    keeps the turn-entry prefetch's probe from finishing until the build
    returns, so it cannot refresh the cache before the GitHub step reads it."""
    from app.core import environment, query_options as qo
    from tests.core.helpers import query_profile

    builder = threading.current_thread()
    threads: list[str] = []
    built = threading.Event()

    def probe(self=None):
        threads.append(threading.current_thread().name)
        if hold_background and threading.current_thread() is not builder:
            built.wait(5)
        return True

    monkeypatch.setattr(type(auth.auth_service), "is_github_authenticated", probe)
    monkeypatch.setattr(environment, "pytest_probe_pending", lambda: False)
    monkeypatch.setattr(qo, "get_security_instructions", lambda *a, **k: "")
    try:
        opts, _ = qo.build_options_from_profile(profile=query_profile())
    finally:
        built.set()
    return opts, threads


def test_the_options_builder_serves_an_expired_true_without_a_probe(monkeypatch):
    """The call site itself: reverting ``stale_ok=True`` there puts the probe
    back on the building thread, which this catches."""
    _age_cache(True, auth._GITHUB_AUTH_TTL_SECONDS + 1)
    opts, threads = _build_options_counting_probes(monkeypatch, hold_background=True)
    # Carried into SessionOptions.extra["github_connected"], the prompt's
    # "# GitHub" section (test_harness_adapter covers that projection).
    assert opts.aih_github_connected is True
    assert threading.current_thread().name not in threads
    assert auth.wait_for_github_auth_refresh(5)
    assert len(threads) == 1  # the prefetch's refresh, joined by the read


def test_the_options_builder_waits_for_the_probe_on_an_expired_false(monkeypatch):
    _age_cache(False, auth._GITHUB_AUTH_NEGATIVE_TTL_SECONDS + 1)
    opts, threads = _build_options_counting_probes(monkeypatch)
    assert opts.aih_github_connected is True  # the sign-in made outside the app
    assert len(threads) == 1


def test_callers_without_stale_ok_keep_the_blocking_read():
    probe = _Probe(value=False)
    _age_cache(True, auth._GITHUB_AUTH_TTL_SECONDS + 1)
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
    _age_cache(True, auth._GITHUB_AUTH_TTL_SECONDS + 1)
    assert auth.is_github_authenticated_cached(probe, stale_ok=True) is False
    assert probe.threads == [threading.current_thread().name]

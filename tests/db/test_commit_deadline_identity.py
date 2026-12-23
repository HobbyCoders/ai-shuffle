"""An unavailable POSIX identity is a lost duplicate, not Windows support."""
from __future__ import annotations

import errno
import os
import socket
import time
from types import SimpleNamespace

import psycopg2
import pytest

from app.db import commit_deadline


@pytest.mark.skipif(os.name == "nt", reason="reuses a raw POSIX descriptor")
@pytest.mark.parametrize("expire", [False, True], ids=["disarm", "expiry"])
def test_missing_initial_identity_never_closes_a_reused_number(monkeypatch, expire):
    watchdog = commit_deadline._CommitWatchdog()
    transport, peer = socket.socketpair()
    stranger, stranger_peer = socket.socketpair()
    real_identity = commit_deadline._identity
    replacement = None
    armed = None
    failure = None

    def lose_before_snapshot(fd):
        nonlocal replacement
        if replacement is None:
            os.close(fd)
            identity = real_identity(fd)
            assert identity is None
            # The snapshot failed; a later open reused that number before arm returned.
            os.dup2(stranger.fileno(), fd)
            replacement = socket.socket(fileno=fd)
            return identity
        return real_identity(fd)

    monkeypatch.setattr(commit_deadline, "_identity", lose_before_snapshot)
    try:
        try:
            armed = watchdog.arm(transport.fileno(), 0.02 if expire else 5.0)
        except OSError as exc:
            failure = exc
        monkeypatch.setattr(commit_deadline, "_identity", real_identity)
        if armed is not None:
            watchdog.bind(armed, real_identity(transport.fileno()), None)
            if expire:
                time.sleep(0.1)
            assert watchdog.disarm(armed) is expire
        assert replacement is not None
        replacement.settimeout(1)
        stranger_peer.settimeout(1)
        replacement.sendall(b"still owned by someone else")
        assert stranger_peer.recv(64) == b"still owned by someone else"
        stranger_peer.sendall(b"ok")
        assert replacement.recv(2) == b"ok"
        assert failure is not None and failure.errno == errno.EBADF
        assert not watchdog._pending and not watchdog._started
        peer.settimeout(1)
        transport.sendall(b"untouched")
        assert peer.recv(9) == b"untouched"
    finally:
        if armed is not None:
            watchdog.disarm(armed)
        # Pre-fix cleanup may have closed this number already. Do not close it twice.
        if replacement is not None:
            if real_identity(replacement.fileno()) == real_identity(stranger.fileno()):
                replacement.close()
            else:
                replacement.detach()
        for item in (transport, peer, stranger, stranger_peer):
            item.close()


@pytest.mark.skipif(os.name == "nt", reason="failed POSIX identity capture")
def test_failed_identity_is_a_lost_connection_before_commit(monkeypatch):
    transport, peer = socket.socketpair()

    class Connection:
        info = SimpleNamespace(backend_pid=None)

        def fileno(self):
            return transport.fileno()

    monkeypatch.setattr(commit_deadline.psycopg2.extensions, "connection", Connection)
    monkeypatch.setattr(commit_deadline, "_identity", lambda fd: None)
    # Close after wrapping, not before: the constructor itself checks the socket.
    real_socket = socket.socket

    def wrap_then_close(*args, **kwargs):
        sock = real_socket(*args, **kwargs)
        os.close(sock.fileno())
        return sock

    monkeypatch.setattr(commit_deadline.socket, "socket", wrap_then_close)
    sent = False
    try:
        with pytest.raises(psycopg2.OperationalError, match="statement not sent"):
            with commit_deadline.bounded_commit(Connection()):
                sent = True
        assert not sent
    finally:
        transport.close()
        peer.close()


def test_commits_do_not_wake_the_watchdog_but_an_earlier_deadline_does(monkeypatch):
    """Waking its thread for every commit cost more CPU than the commits."""
    watchdog = commit_deadline._CommitWatchdog()
    transport, peer = socket.socketpair()
    wakes = []
    notify = watchdog._condition.notify
    monkeypatch.setattr(watchdog._condition, "notify", lambda n=1: (wakes.append(n), notify(n)))
    try:
        for _ in range(200):
            assert watchdog.disarm(watchdog.arm(transport.fileno(), 30.0)) is False
        assert len(wakes) <= 2
        time.sleep(0.05)  # the thread now sleeps towards a deadline that is gone
        overdue = watchdog.arm(transport.fileno(), 0.05)
        peer.settimeout(5)
        assert peer.recv(1) == b""  # disconnected on time all the same
        assert watchdog.disarm(overdue) is True
        assert not watchdog._pending and not watchdog._expired
    finally:
        transport.close()
        peer.close()


def test_a_deadline_armed_after_the_thread_went_idle_still_expires(monkeypatch):
    monkeypatch.setattr(commit_deadline, "_IDLE_SECONDS", 0.02)
    watchdog = commit_deadline._CommitWatchdog()
    for _ in range(2):
        transport, peer = socket.socketpair()
        try:
            overdue = watchdog.arm(transport.fileno(), 0.05)
            peer.settimeout(5)
            assert peer.recv(1) == b""
            assert watchdog.disarm(overdue) is True
            idle_by = time.monotonic() + 5
            while watchdog._looks_at != float("inf"):
                assert time.monotonic() < idle_by
                time.sleep(0.01)
        finally:
            transport.close()
            peer.close()

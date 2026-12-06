"""Focused idle decisions, observational ASGI parity and paused-only holders."""
from __future__ import annotations

import sys

import pytest

if sys.platform == "win32":
    pytest.skip('The devloop is Linux/macOS only: it relies on os.getuid, O_NOFOLLOW, fcntl and SIGHUP', allow_module_level=True)

import asyncio
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.devloop import idle, guardian, observer


def instance(tmp_path):
    states = []
    obj = SimpleNamespace(directory=tmp_path, data={"state": "starting", "app": {}},
                          args=SimpleNamespace(ttl_seconds=0.8, host="127.0.0.1"),
                          fake=SimpleNamespace(log_path=tmp_path / "fake.jsonl"), port=0, vite_port=None)

    def write(**changes):
        obj.data.update(changes)
        states.append(obj.data["state"])

    obj.write = write
    obj.retire = lambda: write(state="stopping")
    obj.states = states
    obj.record_postgres = Mock()
    obj.on_app_exit = Mock()
    return obj


def receipt(lease, **changes):
    app = lease.instance.data["app"]
    app.update(pid=os.getpid(), pid_identity=guardian.identity(os.getpid()))
    record = {"pid": app["pid"], "identity": app["pid_identity"],
              "updated": time.monotonic(), "activity": time.monotonic() - 100,
              "active": 0, "uncertain": False}
    record.update(changes)
    lease.receipt.write_text(json.dumps(record))


def test_draining_turn_without_active_run_prevents_pause():
    # Execute the real busy-proof SQL, not a fixture which returns the desired answer.
    connection = sqlite3.connect(":memory:")
    connection.create_function("NOW", 0, lambda: 0)
    for ddl in ("runs (state TEXT, lease_expires_at INT)", "turns (state TEXT)",
                "background_tasks (status TEXT)", "git_ops (status TEXT)"):
        connection.execute("CREATE TABLE " + ddl)
    db = SimpleNamespace(query=lambda sql: "t" if connection.execute(sql).fetchone()[0] else "f")
    try:
        assert not idle.database_busy(db)
        for state in ("running", "interrupting", "draining"):
            connection.execute("DELETE FROM turns")
            connection.execute("INSERT INTO turns VALUES (?)", (state,))
            assert idle.database_busy(db)
        connection.execute("UPDATE turns SET state='completed'")
        assert not idle.database_busy(db)
    finally:
        connection.close()
    assert idle.database_busy(SimpleNamespace(query=Mock(side_effect=RuntimeError("offline"))))


def test_held_post_redirects_then_resends_unchanged_to_direct_server(tmp_path):
    lease = idle.IdleLease(instance(tmp_path), threading.Event())
    lease.transition("paused")
    holder = idle.PausedPort(lease, "127.0.0.1", 0)
    port = holder.server.server_port
    result, received = [], []
    body = b"original POST body"

    def request():
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        connection.request("POST", "/work?original=1", body=body)
        response = connection.getresponse()
        result.append((response.status, response.getheader("Location"), response.read()))
        connection.close()

    client = threading.Thread(target=request)
    client.start()
    server = None
    try:
        for _ in range(100):
            if lease.requested:
                break
            time.sleep(0.005)
        assert lease.requested and not result
        lease.transition("waking")
        holder.close()  # Accepted connection survives; public port is released.

        class Direct(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", port), Direct)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        lease.transition("ready")
        client.join(3)
        assert result == [(307, "/work?original=1", b"")] and not received
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        connection.request("POST", result[0][1], body=body)
        assert connection.getresponse().status == 200
        connection.close()
        assert received == [("/work?original=1", body)]
    finally:
        lease.stopped.set()
        with lease.condition:
            lease.condition.notify_all()
        if server:
            server.shutdown()
            server.server_close()
        client.join(3)


def test_holder_denies_nonprivate_peer_without_wake(tmp_path, monkeypatch):
    monkeypatch.setattr("app.core.owner_auth.is_private_address", lambda peer: False)
    lease = idle.IdleLease(instance(tmp_path), threading.Event())
    holder = idle.PausedPort(lease, "127.0.0.1", 0)
    try:
        connection = http.client.HTTPConnection("127.0.0.1", holder.server.server_port, timeout=2)
        connection.request("GET", "/")
        assert connection.getresponse().status == 403
        assert not lease.requested
        connection.close()
    finally:
        holder.close()


def bare_observer(app):
    obj = observer.ActivityObserver.__new__(observer.ActivityObserver)
    obj.app, obj.lock = app, threading.Lock()
    obj.active, obj.activity, obj.uncertain = 0, 0, False
    obj.gate_id, obj.gate_until, obj.gate_state, obj.gate_commit_id = None, 0, "open", None
    return obj


def test_observer_http_streaming_identity_and_inflight_pin():
    async def exercise():
        original_scope = {"type": "http", "path": "/unknown", "method": "POST", "headers": []}
        messages = [{"type": "http.request", "body": b"secret-not-retained", "more_body": False}]
        sent = []

        async def receive():
            return messages[0]

        async def send(message):
            sent.append(message)

        async def app(scope, receive_arg, send_arg):
            assert scope is original_scope and receive_arg is receive and send_arg is send
            assert wrapped.active == 1
            assert await receive_arg() is messages[0]
            for chunk in (b"data: first\n\n", b"data: last\n\n"):
                message = {"type": "http.response.body", "body": chunk, "more_body": True}
                await send_arg(message)
                assert sent[-1] is message  # No buffering or copies, including SSE.

        wrapped = bare_observer(app)
        await wrapped(original_scope, receive, send)
        assert wrapped.active == 0 and wrapped.activity > 0 and not wrapped.uncertain
        assert not hasattr(wrapped, "body")
    asyncio.run(exercise())


def lifecycle_clock(obj, monkeypatch):
    """Expire deadlines at lifecycle events, never by racing process startup."""
    obj.args.ttl_seconds = 60
    offset = [0]
    monkeypatch.setattr(idle, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + offset[0]))
    return offset


def test_real_hung_child_hits_pause_deadline_without_deleting_data(tmp_path, monkeypatch):
    obj = instance(tmp_path)
    clock_offset = lifecycle_clock(obj, monkeypatch)
    stopped = threading.Event()
    lease = idle.IdleLease(obj, stopped, seconds=0)
    # These dummy children exercise teardown; the real ASGI gate is covered in
    # test_devloop_shutdown.py, where late requests must complete or get 503.
    monkeypatch.setattr(lease, "close_admission", lambda: True)
    monkeypatch.setattr(lease, "commit_admission", lambda: True)
    real_popen, children = subprocess.Popen, []
    marker = tmp_path / "retained-data"
    marker.write_text("seed and owner work")

    def spawn(*args, **kwargs):
        code = "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);print('ready',flush=True);time.sleep(30)"
        process = real_popen([sys.executable, "-c", code], stdout=subprocess.PIPE, start_new_session=True)
        assert process.stdout.readline() == b"ready\n"
        real_signal = process.send_signal

        def signal_and_expire(signum):
            real_signal(signum)
            if signum == idle.signal.SIGTERM:
                clock_offset[0] += idle.PAUSE_SECONDS + 1

        process.send_signal = Mock(side_effect=signal_and_expire)
        children.append(process)
        return process

    def on_start(process):
        receipt(lease)
        obj.data["app"].update(pid=process.pid, pid_identity=guardian.identity(process.pid))
        record = json.loads(lease.receipt.read_text())
        record.update(pid=process.pid, identity=guardian.identity(process.pid))
        lease.receipt.write_text(json.dumps(record))
        obj.write(state="ready")

    original_write, failure_at = obj.write, []
    began = idle.time.monotonic()

    def write(**changes):
        original_write(**changes)
        if changes.get("state") == "pause-failed":
            failure_at.append(idle.time.monotonic() - began)
            assert children[0].poll() is None and marker.read_text() == "seed and owner work"
            children[0].send_signal.assert_called_once_with(idle.signal.SIGTERM)
            clock_offset[0] += obj.args.ttl_seconds + 1  # Exercise TTL after failed pause.

    obj.write, obj.on_app_start = write, on_start
    db = SimpleNamespace(open=Mock(), publish_descriptor=Mock(), close=Mock(), process=Mock(),
                         query=Mock(return_value="f"))
    monkeypatch.setattr(idle.subprocess, "Popen", spawn)
    idle.supervise(obj, {}, db, lease, threading.Event(), start_vite=Mock(), stop_vite=Mock())
    assert len(failure_at) == 1 and failure_at[0] < obj.args.ttl_seconds
    assert "paused" not in obj.states and "wake disabled" in obj.data["pause_error"]
    assert children[0].poll() == -idle.signal.SIGKILL  # Only final TTL teardown escalates.
    children[0].stdout.close()
    db.open.assert_called_once()
    assert marker.read_text() == "seed and owner work"


@pytest.mark.parametrize("new_work", ["request", "turn", "expired-gate", "lost-commit-ack"])
def test_work_appearing_during_final_recheck_aborts_pause(tmp_path, monkeypatch, new_work):
    obj = instance(tmp_path)
    clock_offset = lifecycle_clock(obj, monkeypatch)
    original_write = obj.write

    def write(**changes):
        original_write(**changes)
        if "pausing" in obj.states and changes.get("state") in ("ready", "pause-failed"):
            clock_offset[0] += obj.args.ttl_seconds + 1

    obj.write = write
    lease = idle.IdleLease(obj, threading.Event(), seconds=0)
    real_popen, children = subprocess.Popen, []

    def spawn(*args, **kwargs):
        process = real_popen([sys.executable, "-c", "import time;time.sleep(30)"], start_new_session=True)
        process.send_signal = Mock(wraps=process.send_signal)
        children.append(process)
        return process

    def on_start(process):
        obj.write(state="ready")

    monkeypatch.setattr(lease, "close_admission", lambda: True)
    monkeypatch.setattr(lease, "commit_admission", lambda:
                        None if new_work == "lost-commit-ack" else new_work != "expired-gate")
    calls = [True, new_work != "request"] + ([True] if new_work in ("expired-gate", "lost-commit-ack") else [])
    lease.idle = lambda: calls.pop(0) if calls else False
    answers = ["f", "t" if new_work == "turn" else "f"]
    db = SimpleNamespace(open=Mock(), publish_descriptor=Mock(), close=Mock(), process=Mock(),
                         query=lambda sql: answers.pop(0))
    obj.on_app_start = on_start
    monkeypatch.setattr(idle.subprocess, "Popen", spawn)
    idle.supervise(obj, {}, db, lease, threading.Event(), start_vite=Mock(), stop_vite=Mock())
    assert "pausing" in obj.states and "paused" not in obj.states
    assert ("pause-failed" in obj.states) == (new_work == "lost-commit-ack")
    children[0].send_signal.assert_not_called()  # No clean-pause SIGTERM; TTL uses killpg.

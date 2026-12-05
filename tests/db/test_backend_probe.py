"""The probe's own process: what it may see, how it ends, and what it costs the worker.

Also runs natively on Windows (ci-instance-identity.yml), so it imports only the probe.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

from app.db import backend_probe

# Set by the Windows job, which starts the runner's own PostgreSQL.
_DSN_ENV = "BACKEND_PROBE_TEST_DSN"
_SECRET = "not-a-real-password-7f3a"


@pytest.fixture
def silent_server() -> Iterator[int]:
    """Accepts TCP and never says a word: what a dead network looks like from here."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        yield server.getsockname()[1]


def _silent_kwargs(port: int) -> dict[str, Any]:
    return {"host": "127.0.0.1", "hostaddr": "127.0.0.1", "port": port, "user": "nobody",
            "password": _SECRET, "dbname": "nothing", "connect_timeout": 60, "sslmode": "disable"}


def test_credentials_reach_the_child_only_on_its_private_channel(
    silent_server: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SOME_API_KEY", "keep-this-from-the-child")
    monkeypatch.setenv("PGSSLMODE", "disable")
    captured: dict[str, Any] = {}
    real_popen = subprocess.Popen

    class Spy(real_popen):  # type: ignore[misc, valid-type]
        def __init__(self, args: Any, **kwargs: Any) -> None:
            captured.update(argv=args, **kwargs)
            source, reply = map(Path, args[-2:])
            assert json.loads(source.read_bytes())["kwargs"]["password"] == _SECRET
            if os.name != "nt":
                assert source.stat().st_mode & 0o777 == 0o600
                assert reply.stat().st_mode & 0o777 == 0o600
                assert source.parent.stat().st_mode & 0o777 == 0o700
            else:
                # CPython uses OW (OWNER RIGHTS, S-1-3-4), not an expanded user SID.
                # It still permits only the owner, SYSTEM and administrators.
                paths = ",".join("'" + str(p).replace("'", "''") + "'"
                                 for p in (source.parent, source, reply))
                # Use .NET directly: PowerShell's Get-Acl module may be unavailable.
                script = (
                    "$ErrorActionPreference = 'Stop'; "
                    f"foreach ($path in @({paths})) {{ $a = if ([IO.Directory]::Exists($path)) "
                    "{ [IO.Directory]::GetAccessControl($path) } else "
                    "{ [IO.File]::GetAccessControl($path) }; "
                    "$owner = $a.GetOwner([System.Security.Principal.SecurityIdentifier]).Value; "
                    "$a.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier]) | "
                    "ForEach-Object { if ($_.IdentityReference.Value -notin "
                    "@($owner,'S-1-3-4','S-1-5-18','S-1-5-32-544')) { "
                    "throw ('Non-private ACL: ' + $_.IdentityReference.Value) } } }"
                )
                acl = real_popen(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                _, error = acl.communicate(timeout=10)
                captured["acl_returncode"] = acl.returncode
                captured["acl_error"] = error.decode(errors="replace")
            super().__init__(args, **kwargs)
            if sys.platform == "linux":
                captured["cmdline"] = Path(f"/proc/{self.pid}/cmdline").read_bytes()

    monkeypatch.setattr(backend_probe, "subprocess", SimpleNamespace(**{**vars(subprocess), "Popen": Spy}))
    with pytest.raises(TimeoutError):
        seconds = 5 if os.name == "nt" else 0.5
        backend_probe.BackendProbe().read([1], (), _silent_kwargs(silent_server), seconds)
    assert captured.get("acl_returncode", 0) == 0, captured.get("acl_error")
    assert _SECRET not in " ".join(captured["argv"])
    assert _SECRET.encode() not in captured.get("cmdline", b"")
    assert _SECRET not in json.dumps(captured["env"])
    assert "SOME_API_KEY" not in captured["env"]
    assert captured["env"].get("PGSSLMODE") == "disable", "libpq must connect like the pool does"
    assert not any(captured.get(key) == subprocess.PIPE for key in ("stdin", "stdout", "stderr"))
    for filename in captured["argv"][-2:]:
        assert not Path(filename).exists(), "request and answer removed after timeout"
    assert not Path(captured["argv"][-1]).parent.exists()
    if os.name == "nt":
        assert captured["creationflags"] & subprocess.CREATE_NO_WINDOW


def test_null_identity_is_no_answer() -> None:
    with pytest.raises(backend_probe.NoAnswer):
        backend_probe._parse(b'{"rows": [[1, "active", null, null, null, 0]]}', [1])


@pytest.mark.parametrize("outcome", ["success", "malformed", "process", "thread"])
def test_private_files_are_removed_on_every_exit(outcome, tmp_path, monkeypatch) -> None:
    paths = []
    real_directory = backend_probe.tempfile.TemporaryDirectory

    def directory(*args, **kwargs):
        result = real_directory(*args, dir=tmp_path, **kwargs)
        paths.append(Path(result.name))
        return result

    monkeypatch.setattr(backend_probe.tempfile, "TemporaryDirectory", directory)
    script = tmp_path / "child.py"
    reply = '{"rows": []}' if outcome == "success" else "not json"
    script.write_text(f"import sys\nwith open(sys.argv[3], 'r+b') as f: f.write({reply!r}.encode())\n")
    monkeypatch.setattr(backend_probe, "_CHILD", script)
    if outcome in ("process", "thread"):
        def refuse(*args, **kwargs):
            raise RuntimeError("unavailable")
        if outcome == "process":
            monkeypatch.setattr(backend_probe, "subprocess", SimpleNamespace(
                **{**vars(subprocess), "Popen": refuse},
            ))
        else:
            monkeypatch.setattr(threading.Thread, "start", refuse)
    probe = backend_probe.BackendProbe()
    try:
        if outcome == "success":
            assert probe.read([1], (), {"password": _SECRET}, 2) == {}
        else:
            with pytest.raises((backend_probe.NoAnswer, RuntimeError)):
                probe.read([1], (), {"password": _SECRET}, 2)
    finally:
        probe.close()
    assert paths and not any(path.exists() for path in paths)


def test_a_refused_connection_reports_only_a_type_name() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
    with pytest.raises(backend_probe.NoAnswer) as caught:
        backend_probe.BackendProbe().read([1], (), _silent_kwargs(port), 15)
    assert str(caught.value) == "OperationalError"


@pytest.mark.skipif(_DSN_ENV not in os.environ, reason="needs a PostgreSQL to ask")
def test_the_child_starts_and_answers_from_this_install() -> None:
    """Native interpreter, -I -S, psycopg2's own libraries: what a desktop install runs."""
    dsn = os.environ[_DSN_ENV]
    assert backend_probe.BackendProbe().read([1], (dsn,), {}, 30) == {}

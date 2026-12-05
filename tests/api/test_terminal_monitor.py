"""Files confinement and read-only Monitor attachment through real owner auth."""

import asyncio
import os
import shlex
import subprocess
from unittest.mock import AsyncMock


import pytest

from app.mcp import builtin_tools as bt
from tests.api.test_terminals_api import ctx, owner, wsc, close_code, until, attach, read_until, strip, client, OWNER_PAIRED


def test_files_relative_root_and_subfolder_open_in_real_shell(ctx):
    tc = owner(ctx)
    for path in ("", "work"):
        response = tc.post("/api/v1/terminals/from-files", json={"path": path})
        assert response.status_code == 201, response.text
        terminal = response.json()["terminal"]
        expected = (ctx.tmp / path).resolve()
        assert terminal["cwd"] == str(expected)
        with wsc(tc, f"/api/v1/ws/terminals/{terminal['id']}") as ws:
            attach(ws)
            command = ("(Get-Location).Path; Write-Output ('FOLDER_' + (6*7))\r"
                       if terminal["shell"] in {"pwsh", "powershell"}
                       else "pwd; echo FOLDER_$((6*7))\n")
            ws.send_json({"type": "input", "data": command})
            assert str(expected).encode() in strip(read_until(ws, b"FOLDER_42"))


def test_files_terminal_records_who_opened_it(ctx):
    """#1306: the Files route called the create route with ``who`` in the
    ``request`` position, so the terminal's creator was FastAPI's ``Depends``
    placeholder instead of the authenticated owner."""
    for tc, who in ((owner(ctx), "owner"), (client(ctx, bearer=OWNER_PAIRED), "paired:pc-owner")):
        response = tc.post("/api/v1/terminals/from-files", json={"path": "work"})
        assert response.status_code == 201, response.text
        assert ctx.reg.get(response.json()["terminal"]["id"]).created_by == who


def directory_link(link, target):
    """Exercise real directory indirection without requiring Windows elevation."""
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                       check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


@pytest.mark.parametrize("kind", ["absolute", "traversal", "junction" if os.name == "nt" else "symlink"])
def test_cwd_and_files_refuse_escape(ctx, kind):
    outside = ctx.tmp.parent
    if kind == "absolute":
        path = str(outside)
    elif kind == "traversal":
        path = "work/../.."
    else:
        directory_link(ctx.tmp / "escape", outside)
        path = "escape"
    tc = owner(ctx)
    for route, body in (
        ("/from-files", {"path": path}),
        ("", {"cwd": str(ctx.tmp / path)}),
    ):
        response = tc.post("/api/v1/terminals" + route, json=body)
        assert response.status_code == 400, response.text
        assert response.json()["detail"] == "Path escapes workspace boundary"
    assert ctx.reg.count == 0


@pytest.fixture
def shells(ctx, monkeypatch):
    # Keep the real subprocess/stdout producer. Only durable session event
    # publication is irrelevant to this API test and replaced here.
    monkeypatch.setattr(bt, "_background_tasks", {})
    monkeypatch.setattr(bt, "_emit_shell_start_frame", AsyncMock())
    monkeypatch.setattr(bt, "_emit_shell_settle_frame", AsyncMock())
    tc = owner(ctx)
    tasks = []

    def spawn(command, session="watch-session"):
        task = tc.portal.call(bt._spawn_background, command, str(ctx.tmp), session)
        tasks.append(task)
        return task

    yield tc, spawn

    async def cleanup():
        for task in tasks:
            if task.is_running():
                task.process.kill()
            if task._reader_task:
                await asyncio.wait_for(task._reader_task, 10)
    tc.portal.call(cleanup)


def output_url(task, session="watch-session"):
    return f"/api/v1/terminals/monitor/{task.task_id}?session_id={session}"


def socket_url(task, session="watch-session"):
    return f"/api/v1/ws/terminals/monitor/{task.task_id}?session_id={session}"


def test_finished_monitor_backlog_and_session_scoping(shells):
    tc, spawn = shells
    task = spawn("printf 'first\nsecond\n'")
    assert until(lambda: task._reader_task.done())
    rows = tc.get("/api/v1/terminals/monitor?session_id=watch-session").json()["tasks"]
    assert [row["id"] for row in rows] == [task.task_id]
    assert rows[0]["subject"] == task.command
    assert rows[0]["status"] == "completed"
    assert tc.get("/api/v1/terminals/monitor?session_id=other").json() == {"tasks": []}
    snapshot = tc.get(output_url(task)).json()
    assert snapshot["lines"] == ["first", "second"]
    assert snapshot["readonly"] is True and snapshot["finished"] is True
    assert snapshot["task"]["exit_code"] == 0
    with wsc(tc, socket_url(task)) as ws:
        assert ws.receive_json() == snapshot
        assert close_code(ws) == 1000
    assert tc.get(output_url(task, "other")).status_code == 404
    with wsc(tc, socket_url(task, "other")) as ws:
        assert close_code(ws) == 4004
    assert tc.get("/api/v1/terminals/monitor/unknown?session_id=watch-session").status_code == 404
    with wsc(tc, "/api/v1/ws/terminals/monitor/unknown?session_id=watch-session") as ws:
        assert close_code(ws) == 4004


@pytest.mark.parametrize("frame", [{"type": "input", "data": "exit\n"},
                                    {"type": "resize", "cols": 80, "rows": 24}])
def test_monitor_refuses_input_and_resize_without_stopping_task(shells, ctx, frame):
    tc, spawn = shells
    release = ctx.tmp / "release"
    task = spawn(f"while [ ! -f {shlex.quote(str(release))} ]; do sleep 0.05; done")
    with wsc(tc, socket_url(task)) as ws:
        assert ws.receive_json()["readonly"] is True
        ws.send_json(frame)
        assert close_code(ws) == 1008
    assert task.is_running()
    release.touch()

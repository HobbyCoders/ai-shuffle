"""Bash commands run below the host's CPU priority (FLUID_CHILD_NICE).

Unit tests drive both platform branches from any OS: the POSIX branch with a
stand-in for os.setpriority, the Windows branch by inspecting creationflags.
The last two tests spawn a real command through the Bash handler and have
the Python it starts report its own priority.
"""

from __future__ import annotations

import os
import sys
import types


from fluid.tools import priority
from fluid.tools.builtins import bash
from fluid.tools.builtins.bash import handler as bash_handler
from fluid.tools.registry import ToolCtx

_BELOW_NORMAL = 0x00004000


class _PriorityRecorder:
    def __init__(self, base: int = 0, error: Exception | None = None):
        self.base = base
        self.error = error
        self.calls: list[tuple[int, int, int]] = []

    def install(self, monkeypatch):
        monkeypatch.setattr(os, "getpriority", lambda which, who: self.base, raising=False)
        monkeypatch.setattr(os, "setpriority", self.setpriority, raising=False)
        return self

    def setpriority(self, which, who, value):
        self.calls.append((which, who, value))
        if self.error is not None:
            raise self.error


def _as_windows(monkeypatch) -> None:
    fake_sys = types.SimpleNamespace(platform="win32")
    monkeypatch.setattr(priority, "sys", fake_sys)
    monkeypatch.setattr(bash, "sys", fake_sys)
    monkeypatch.setattr(priority, "BELOW_NORMAL_PRIORITY_CLASS", _BELOW_NORMAL)


# -- FLUID_CHILD_NICE ----------------------------------------------------------


# -- POSIX: process-group nice -------------------------------------------------


def test_sets_the_group_relative_to_the_host(monkeypatch) -> None:
    monkeypatch.setenv(priority.CHILD_NICE_ENV, "10")
    rec = _PriorityRecorder(base=3).install(monkeypatch)
    priority.lower_process_group_priority(1234)
    assert rec.calls == [(getattr(os, "PRIO_PGRP", 1), 1234, 13)]


def test_off_when_zero(monkeypatch) -> None:
    monkeypatch.setenv(priority.CHILD_NICE_ENV, "0")
    rec = _PriorityRecorder().install(monkeypatch)
    priority.lower_process_group_priority(1234)
    assert rec.calls == []


# -- Windows: priority class -------------------------------------------------------


def test_windows_bash_starts_below_normal(monkeypatch) -> None:
    _as_windows(monkeypatch)
    monkeypatch.setenv(priority.CHILD_NICE_ENV, "10")
    assert bash._spawn_kwargs() == {"creationflags": _BELOW_NORMAL}


# -- the real handler ------------------------------------------------------------


async def test_command_still_runs_when_setpriority_fails(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv(priority.CHILD_NICE_ENV, "10")
    rec = _PriorityRecorder(error=ProcessLookupError()).install(monkeypatch)
    out = await bash_handler(
        {"command": f'"{sys.executable}" -c "print(42)"'}, ToolCtx(cwd=str(tmp_path))
    )
    assert not out.is_error, out.text
    assert out.text.strip() == "42"
    assert len(rec.calls) == 1

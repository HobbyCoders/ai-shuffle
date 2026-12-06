"""Grep engine edges with a fake ripgrep (timeouts, errors, credential-file
withholding, single-file targets, the global cap) and the pure-Python
fallback's own validation and bounds; plus the shared walk/glob helpers."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from fluid.tools.builtins import grep as grep_mod
from fluid.tools.registry import ToolCtx


class FakeRgProc:
    """Stands in for an rg subprocess: canned stdout and stderr streams, an exit
    status, and a record of being killed. ``hang`` keeps both streams open and
    the process alive until it is killed. Build it inside a running loop."""

    def __init__(self, returncode=0, stdout=b"", stderr=b"", hang=False) -> None:
        self.returncode: int | None = None
        self.killed = False
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stdout.feed_data(stdout)
        self.stderr.feed_data(stderr)
        self._exited = asyncio.Event()
        if not hang:
            self._exit(returncode)

    def _exit(self, code: int) -> None:
        self.returncode = code
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self._exited.set()

    def kill(self) -> None:
        self.killed = True
        if self.returncode is None:
            self._exit(-9)

    async def wait(self) -> int:
        await self._exited.wait()
        assert self.returncode is not None
        return self.returncode


_Proc = FakeRgProc


@pytest.fixture
def fake_rg(monkeypatch):
    state: dict = {"calls": []}

    async def fake_exec(*args, **kwargs):
        state["calls"].append((list(args), kwargs))
        return state["proc"]

    monkeypatch.setattr(grep_mod.shutil, "which", lambda _name: "/usr/bin/rg")
    monkeypatch.setattr(grep_mod.asyncio, "create_subprocess_exec", fake_exec)
    return state


async def _grep(tmp_path: Path, **input):
    return await grep_mod.handler({"pattern": "needle", **input}, ToolCtx(cwd=str(tmp_path)))


async def test_rg_timeout_kills_and_reports(tmp_path, fake_rg, monkeypatch) -> None:
    fake_rg["proc"] = proc = _Proc(hang=True)
    monkeypatch.setattr(grep_mod, "RG_TIMEOUT_S", 0.01)
    outcome = await _grep(tmp_path)
    assert outcome.is_error and "search timed out after 0.01s" in outcome.text
    assert proc.killed


async def test_rg_error_exit_is_an_error_with_stderr(tmp_path, fake_rg) -> None:
    fake_rg["proc"] = _Proc(returncode=2, stderr=b"regex parse error: unclosed group")
    outcome = await _grep(tmp_path, pattern="(")
    assert outcome.is_error and "rg error: regex parse error" in outcome.text
    fake_rg["proc"] = _Proc(returncode=2)
    assert "rg exited 2" in (await _grep(tmp_path)).text


async def test_rg_withholds_credential_file_hits_and_caps_globally(tmp_path, fake_rg) -> None:
    # The credential hit arrives before the cap: the stream stops at the cap,
    # so a hit after it is never read and never counted.
    lines = ["./.env\x001:needle=secret"] + [f"./src/f{i}.py\x00{i}:needle" for i in range(5)]
    fake_rg["proc"] = _Proc(stdout=("\n".join(lines) + "\n").encode())
    outcome = await _grep(tmp_path, limit=3)
    assert "needle=secret" not in outcome.text
    assert "hits in credential-pattern files" in outcome.text
    assert "[search truncated: match cap 3 reached" in outcome.text
    assert f"{tmp_path}{os.sep}src/f0.py:0:needle" in outcome.text


async def test_rg_paths_are_parsed_through_the_nul_before_the_newline(
    tmp_path, fake_rg
) -> None:
    """#1778: a file name may hold a newline; the NUL rg prints after the
    path (``--null``) is where the path ends, not the first newline."""
    fake_rg["proc"] = _Proc(stdout=(
        b"./.env.site\nconfig\x001:needle=secret\n"
        b"./a\nb.py\x002:needle plain\n"
        b"./src/c.py\x003:needle: x:4: y\n"
    ))
    outcome = await _grep(tmp_path, no_ignore=True)
    args, _ = fake_rg["calls"][0]
    assert "--null" in args
    assert "needle=secret" not in outcome.text
    assert "hits in credential-pattern files" in outcome.text
    assert f"{tmp_path}{os.sep}a\nb.py:2:needle plain" in outcome.text
    assert f"{tmp_path}{os.sep}src/c.py:3:needle: x:4: y" in outcome.text


async def test_repeat_search_returns_a_pointer(tmp_path, fake_rg) -> None:
    fake_rg["proc"] = _Proc(stdout=b"./a.py\x001:needle\n")
    ctx = ToolCtx(cwd=str(tmp_path))
    first = await grep_mod.handler({"pattern": "needle"}, ctx)
    second = await grep_mod.handler({"pattern": "needle"}, ctx)
    assert "a.py:1:needle" in first.text
    assert second.text != first.text and "a.py:1:needle" not in second.text


# ─── pure-Python fallback ────────────────────────────────────────────────────


@pytest.fixture
def no_rg(monkeypatch):
    monkeypatch.setattr(grep_mod.shutil, "which", lambda _name: None)


async def test_fallback_invalid_pattern_and_bad_glob(tmp_path, no_rg) -> None:
    outcome = await _grep(tmp_path, pattern="(")
    assert outcome.is_error and "invalid pattern" in outcome.text
    outcome = await _grep(tmp_path, glob="*.{py")
    assert outcome.is_error and "unsupported glob" in outcome.text


async def test_fallback_withholds_credential_files_and_skips_big_or_binary(
    tmp_path, no_rg, monkeypatch
) -> None:
    (tmp_path / ".env").write_text("needle=secret\n")
    (tmp_path / "bin.dat").write_bytes(b"needle\0\0")
    (tmp_path / "big.txt").write_text("needle\n" * 10)
    (tmp_path / "ok.txt").write_text("needle\n")
    monkeypatch.setattr(grep_mod, "MAX_FILE_BYTES", 20)
    # no_ignore: .env is hidden, so a default search skips it like ripgrep.
    outcome = await _grep(tmp_path, no_ignore=True)
    assert "ok.txt:1:needle" in outcome.text
    assert "secret" not in outcome.text and "bin.dat" not in outcome.text
    assert "big.txt" not in outcome.text
    assert "hits in credential-pattern files" in outcome.text


async def test_fallback_cap_and_deadline_notes(tmp_path, no_rg, monkeypatch) -> None:
    for i in range(3):
        (tmp_path / f"f{i}.txt").write_text("needle\nneedle\n")
    outcome = await _grep(tmp_path, limit=3)
    assert "match cap 3 reached" in outcome.text

    monkeypatch.setattr(grep_mod, "FALLBACK_DEADLINE_S", -1.0)
    outcome = await _grep(tmp_path)
    assert "deadline reached after 0 files" in outcome.text


# ─── walk / glob helpers ─────────────────────────────────────────────────────

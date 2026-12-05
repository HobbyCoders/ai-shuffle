"""CLI gaps closed against Claude Code / Codex expectations (offline):

* ``fluid sessions`` listing rows and their table rendering;
* ``--resume`` / ``--continue`` building an engine on the EXISTING session so
  the native loop's rehydration runs (deferred catalog, compaction events);
* ``/context`` (``/usage``), ``/tools`` and ``/skills`` REPL rendering.
"""

import asyncio
import io
import json
from collections.abc import AsyncIterator

import pytest

from fluid.cli.__main__ import SessionNotFound, main, run_once
from fluid.cli.config import latest_session_id, list_sessions, make_engine, make_store
from fluid.cli.repl import Repl
from fluid.config.loader import BUILTIN_DEFAULTS
from fluid.config.model import HarnessConfig
from fluid.events.model import ContextCompaction
from fluid.providers.base import ProviderCaps, ProviderRequest, StreamChunk
from fluid.tools.inproc import create_inproc_server, tool
from fluid.tools.registry import ToolRegistry


def _text(text: str) -> list[StreamChunk]:
    return [
        StreamChunk("message_start", {"usage": {"input_tokens": 10}}),
        StreamChunk("block_start", {"index": 0, "block_type": "text"}),
        StreamChunk("text_delta", {"index": 0, "text": text}),
        StreamChunk("block_stop", {"index": 0}),
        StreamChunk("usage", {"usage": {"output_tokens": 5}, "stop_reason": "end_turn"}),
        StreamChunk("message_stop", {}),
    ]


class ScriptedProvider:
    name = "anthropic"
    caps = ProviderCaps(explicit_cache_breakpoints=True, max_cache_breakpoints=4)

    def __init__(self, scripts: list[list[StreamChunk]]) -> None:
        self.scripts = scripts
        self.calls = 0
        self.requests: list[ProviderRequest] = []

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        script = self.scripts[min(self.calls, len(self.scripts) - 1)]
        self.calls += 1
        for chunk in script:
            yield chunk


def _config() -> HarnessConfig:
    return HarnessConfig.from_dict(BUILTIN_DEFAULTS)


# ─── sessions listing ────────────────────────────────────────────────────────


def test_list_sessions_newest_first_and_limit(tmp_path) -> None:
    store = make_store(tmp_path)
    ids = []
    for i in range(3):
        provider = ScriptedProvider([_text(f"r{i}")])
        meta = asyncio.run(store.create_session())
        ids.append(meta.session_id)
        asyncio.run(run_once(_config(), store, f"q{i}", provider=provider,
                             out=io.StringIO(), session_id=meta.session_id))
    # Rewrite timestamps so ordering is deterministic regardless of clock granularity.
    for i, sid in enumerate(ids):
        log = tmp_path / f"{sid}.jsonl"
        lines = [json.loads(l) for l in log.read_text().splitlines() if l.strip()]
        for rec in lines:
            if rec["t"] == "meta":
                rec["created_at"] = 1000.0 + i
            elif rec["t"] == "node":
                rec["node"]["ts"] = 2000.0 + i
        log.write_text("\n".join(json.dumps(r) for r in lines) + "\n")
    rows = list_sessions(tmp_path)
    assert [r["session_id"] for r in rows] == list(reversed(ids))
    assert [r["session_id"] for r in list_sessions(tmp_path, limit=1)] == [ids[-1]]
    assert latest_session_id(tmp_path) == ids[-1]


# ─── resume ──────────────────────────────────────────────────────────────────


def test_run_once_resume_builds_on_existing_session(tmp_path) -> None:
    store = make_store(tmp_path)
    first = ScriptedProvider([_text("first reply")])
    asyncio.run(run_once(_config(), store, "remember me", provider=first, out=io.StringIO()))
    sid = list_sessions(tmp_path)[0]["session_id"]

    # A fresh store (new process) and a fresh engine against the stored session.
    store2 = make_store(tmp_path)
    second = ScriptedProvider([_text("second reply")])
    out = io.StringIO()
    rc = asyncio.run(run_once(_config(), store2, "and again", provider=second,
                              out=out, session_id=sid))
    assert rc == 0
    assert "second reply" in out.getvalue()
    # Still one session, now holding both turns, and the model saw the old history.
    rows = list_sessions(tmp_path)
    assert [r["session_id"] for r in rows] == [sid]
    assert rows[0]["nodes"] == 4
    history_text = " ".join(m.text() for m in second.requests[0].messages)
    assert "remember me" in history_text and "first reply" in history_text


def test_resume_rehydrates_compaction_and_deferred_catalog(tmp_path) -> None:
    @tool("touch", "Touch marker", {"type": "object", "properties": {}})
    async def touch(args: dict) -> dict:
        return {"content": [{"type": "text", "text": "touched"}]}

    def registry() -> ToolRegistry:
        r = ToolRegistry()
        r.register_inproc(create_inproc_server("m", [touch]), defer=True)
        return r

    store = make_store(tmp_path)
    first = ScriptedProvider([_text("ok")])
    sid: str = ""

    async def first_run() -> None:
        nonlocal sid
        meta = await store.create_session()
        sid = meta.session_id
        engine = make_engine(_config(), store, provider=first, session_id=sid,
                             registry=registry())
        repl = Repl(engine, sid, out=io.StringIO())
        await repl.run_turn("hi")
        # A persisted compaction decision the resumed engine must replay.
        await store.append_event(sid, ContextCompaction(
            session_id=sid, seq=999, tier=1, reason="test", trimmed=[], spans=[],
        ))
        await engine.aclose()

    asyncio.run(first_run())
    assert "+ mcp__m__: touch" in first.requests[0].messages[0].text()

    store2 = make_store(tmp_path)
    second = ScriptedProvider([_text("ok again")])

    async def resumed_run() -> None:
        engine = make_engine(_config(), store2, provider=second, session_id=sid,
                             registry=registry())
        repl = Repl(engine, sid, out=io.StringIO())
        await repl.run_turn("again")
        assert engine._deferred_rehydrated and engine._compaction_rehydrated
        assert "mcp__m__touch" in engine._deferred_announced
        await engine.aclose()

    asyncio.run(resumed_run())
    # The catalog was already in the stored history, so it is not announced again.
    last_user = second.requests[0].messages[-1].text()
    assert "+ mcp__m__: touch" not in last_user


def test_resume_unknown_session_is_an_error(tmp_path, capsys) -> None:
    store = make_store(tmp_path)
    with pytest.raises(SessionNotFound):
        asyncio.run(run_once(_config(), store, "x", provider=ScriptedProvider([_text("x")]),
                             out=io.StringIO(), session_id="ses_missing"))
    assert main(["run", "--store", str(tmp_path), "--continue", "hi"]) == 2
    assert "no such session" in capsys.readouterr().err


# ─── environment block ───────────────────────────────────────────────────────


# ─── /context, /tools, /skills ───────────────────────────────────────────────

"""Every stored assistant reply names the model that answered it (#1643).

The session API reads a message's model from the stored node's
``provider_meta["model"]``. Each engine path (native, delegated Claude Code,
ACP/Antigravity) runs real turns here, switches model mid-chat, and the
transcript reopened from disk must still name, per reply, the model that
produced it.
"""

from __future__ import annotations

import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path

from fluid.engine.native import NativeLoop
from fluid.events import UserTurn
from fluid.events.ops import SetModel
from fluid.permissions.engine import PermissionEngine
from fluid.providers.base import ProviderCaps, ProviderRequest, StreamChunk
from fluid.store.jsonl import JsonlStore
from fluid.tools.registry import ToolRegistry

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
SID = "ses_model_meta"


async def _reopened_models(directory: Path) -> list[str | None]:
    """The model of each assistant node on the saved path, as a restart reads it."""
    store = JsonlStore(directory)
    try:
        meta = await store.get_session(SID)
        assert meta is not None and meta.head_node_id, "the session was never saved"
        path = await store.load_path(SID, meta.head_node_id)
        return [n.message.provider_meta.get("model") for n in path
                if n.message.role == "assistant"]
    finally:
        store.close()


async def _turn(loop, text: str) -> None:
    await loop.submit(UserTurn(content=text))
    await loop.wait_turn()


class _Replies:
    """Answers each call with one text block. A call whose request model is in
    ``served`` reports that served model; a prompt of ``fail`` streams text and
    then fails, so the turn stores an interrupted node."""

    name = "anthropic"
    caps = ProviderCaps()

    def __init__(self, served: dict[str, str]) -> None:
        self.served = served

    async def stream(self, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
        start: dict = {"usage": {"input_tokens": 10}}
        if request.model in self.served:
            start["message"] = {"model": self.served[request.model]}
        yield StreamChunk("message_start", start)
        yield StreamChunk("block_start", {"index": 0, "block_type": "text"})
        yield StreamChunk("text_delta", {"index": 0, "text": "ok"})
        last = request.messages[-1].content[-1]
        if getattr(last, "text", "") == "fail":
            yield StreamChunk("error", {"message": "fixture failure", "retriable": False})
            return
        yield StreamChunk("block_stop", {"index": 0})
        yield StreamChunk("usage", {"usage": {"input_tokens": 10, "output_tokens": 1},
                                    "stop_reason": "end_turn"})
        yield StreamChunk("message_stop", {})


async def test_native_replies_keep_the_model_that_answered(tmp_path) -> None:
    store = JsonlStore(tmp_path)
    loop = NativeLoop(
        provider=_Replies({"claude-opus-5": "claude-opus-5-20261201"}), store=store,
        model="claude-sonnet-5", registry=ToolRegistry(),
        permissions=PermissionEngine("never_ask"), session_id=SID,
    )
    try:
        await _turn(loop, "one")
        # Mid-chat switch; the provider serves a dated id for the alias.
        await loop.submit(SetModel(model="claude-opus-5"))
        await _turn(loop, "two")
        # A reply cut by a provider error is stored interrupted, with its model.
        await _turn(loop, "fail")
    finally:
        await loop.aclose()
        store.close()
    assert await _reopened_models(tmp_path) == [
        "claude-sonnet-5", "claude-opus-5-20261201", "claude-opus-5-20261201",
    ]


async def test_delegated_replies_keep_the_model_each_frame_names(tmp_path) -> None:
    from fluid.engine.delegated import DelegatedLoop

    script = {"turns": [
        [{"op": "text", "text": "first", "model": "claude-sonnet-5"}, {"op": "result"}],
        [{"op": "text", "text": "second", "model": "claude-opus-5"}, {"op": "result"}],
        # The CLI's own lines (an API error notice) name no real model.
        [{"op": "text", "text": "notice", "model": "<synthetic>"}, {"op": "result"}],
    ]}
    script_path = tmp_path / "script.json"
    script_path.write_text(json.dumps(script), encoding="utf-8")
    store = JsonlStore(tmp_path / "store")
    loop = DelegatedLoop(
        store=store, model="claude-sonnet-5", session_id=SID, cwd=str(tmp_path),
        claude_cmd=[sys.executable, str(FIXTURES / "fake_claude_script.py")],
        env={"FAKE_CLAUDE_SCRIPT": str(script_path)},
    )
    try:
        await _turn(loop, "one")
        await loop.submit(SetModel(model="claude-opus-5"))
        await _turn(loop, "two")
        await _turn(loop, "three")
    finally:
        await loop.aclose()
        store.close()
    assert await _reopened_models(tmp_path / "store") == [
        "claude-sonnet-5", "claude-opus-5", None,
    ]


async def test_acp_replies_keep_the_model_each_prompt_went_to(tmp_path) -> None:
    from fluid.engine.acp.antigravity import AntigravitySpec
    from fluid.engine.acp.loop import AcpLoop

    spec = AntigravitySpec.build(sys.executable, auth_mode="oauth-personal",
                                 home=str(tmp_path / "home"))
    spec.argv = [sys.executable, "-I", str(FIXTURES / "fake_acp_agent.py")]
    assert spec.env is not None
    spec.env.update({"FAKE_ACP_LOG": str(tmp_path / "agent.log"),
                     "FAKE_ACP_STATE": str(tmp_path), "FAKE_ACP_SIGNED_IN": "1"})
    store = JsonlStore(tmp_path / "store")
    loop = AcpLoop(store=store, spec=spec, session_id=SID, cwd=str(tmp_path),
                   model="gemini-3.1-pro")
    try:
        await _turn(loop, "stream")
        await loop.submit(SetModel(model="gemini-3.8-flash"))
        await _turn(loop, "stream")
    finally:
        await loop.aclose()
        store.close()
    assert await _reopened_models(tmp_path / "store") == [
        "gemini-3.1-pro", "gemini-3.8-flash",
    ]

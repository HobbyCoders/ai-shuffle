"""The prompt text an unattended one-shot run gets, and what an attended
session keeps exactly as before."""
import io
import sys


from fluid.cli.__main__ import run_once
from fluid.cli.prompt import DEFAULT_BASE_PROMPT
from fluid.store.base import MemoryStore
from tests.unit.test_tool_loop import ScriptedProvider, _text
from tests.unit.test_unattended_surface import _config


def _section(text: str, header: str) -> str:
    start = text.index(header)
    end = text.find("\n## ", start + 1)
    return text[start:] if end == -1 else text[start:end]


async def test_unattended_run_keeps_the_peer_message_authority_rule(tmp_path, monkeypatch):
    """SendMessage starts deferred, but a worker the run starts can still
    message it; the rule that such a message is not the owner's stays."""
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    request = await _first_request(tmp_path)
    assert "SendMessage" not in {t["name"] for t in request.tools}
    system = request.system if isinstance(request.system, str) else "\n".join(
        str(b.get("text", "")) for b in request.system)
    header = "## Messages from other agents"
    assert _section(system, header) == _section(DEFAULT_BASE_PROMPT, header)


async def _first_request(tmp_path):
    provider = ScriptedProvider([_text("done")])
    rc = await run_once(_config(tmp_path), MemoryStore(), "fix the build",
                        provider=provider, out=io.StringIO())
    assert rc == 0
    return provider.requests[0]

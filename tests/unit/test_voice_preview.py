import asyncio
import base64
import io
import json
import wave
from unittest.mock import AsyncMock
import pytest
from app.core import voice_preview

class Socket:
    def __init__(self, events): self.events = events; self.sent = []
    async def send(self, raw): self.sent.append(json.loads(raw))
    async def recv(self): return json.dumps({"type":"session.started"})
    def __aiter__(self): return self
    async def __anext__(self):
        if not self.events: raise StopAsyncIteration
        await asyncio.sleep(0)
        return json.dumps(self.events.pop(0))
    async def __aenter__(self): return self
    async def __aexit__(self, *args): pass

@pytest.mark.asyncio
async def test_real_live_sample_protocol_wav_and_close(monkeypatch):
    frame = base64.b64encode(b"\xff\x0f" * 2400).decode()
    silence = base64.b64encode(bytes(48000)).decode()
    socket = Socket([{"type":"session.output_transcript.delta", "delta":"Hello"},
        {"type":"session.output_audio.delta", "delta":frame},
        {"type":"session.output_audio.delta", "delta":silence}])
    monkeypatch.setattr(voice_preview, "connect", lambda *a, **kw: socket)
    data = await voice_preview.generate_live_preview("secret", "quartz")
    assert socket.sent[0]["session"]["model"] == "gpt-live-1"
    assert socket.sent[0]["session"]["audio"]["output"]["voice"] == "quartz"
    assert socket.sent[-1] == {"type":"session.close"}
    with wave.open(io.BytesIO(data)) as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (24000,1,2)
        assert wav.getnframes() == 7200
    assert voice_preview._active_previews == 0

@pytest.mark.asyncio
async def test_preview_cancellation_releases_upstream_and_capacity(monkeypatch):
    started=asyncio.Event()
    class WaitingSocket(Socket):
        async def __anext__(self):
            started.set()
            await asyncio.Future()
    socket=WaitingSocket([])
    monkeypatch.setattr(voice_preview, "connect", lambda *a, **kw: socket)
    task=asyncio.create_task(voice_preview.generate_live_preview("secret", "stone"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError): await task
    assert socket.sent[-1] == {"type":"session.close"}
    assert voice_preview._active_previews == 0

@pytest.mark.asyncio
async def test_preview_capacity_and_errors_release_slots(monkeypatch):
    monkeypatch.setattr(voice_preview, "_active_previews", 2)
    with pytest.raises(Exception) as error:
        await voice_preview.generate_live_preview("secret", "stone")
    assert error.value.status_code == 429
    monkeypatch.setattr(voice_preview, "_active_previews", 0)
    monkeypatch.setattr(voice_preview, "_generate", AsyncMock(side_effect=ValueError("no voice")))
    with pytest.raises(ValueError): await voice_preview.generate_live_preview("secret", "stone")
    assert voice_preview._active_previews == 0

@pytest.mark.asyncio
@pytest.mark.parametrize("subscription", [False, True])
async def test_grok_sample_uses_its_own_voice_protocol_and_key(monkeypatch, subscription):
    from app.core.provider import fluid_credentials
    from app.core.voice_models import SUPERGROK_MODEL
    frame = base64.b64encode(b"\xff\x0f" * 2400).decode()
    class GrokSocket(Socket):
        # No voice echoed, and no status on the finished response: still a sample.
        async def recv(self): return json.dumps({"type": "session.updated", "session": {"voice": None}})
    socket = GrokSocket([{"type": "response.output_audio.delta", "delta": frame},
                         {"type": "response.done", "response": {"status": None}}])
    connections = []
    def connect(url, **kwargs):
        connections.append((url, kwargs))
        return socket
    monkeypatch.setattr(voice_preview, "connect", connect)
    if subscription:
        load = AsyncMock(return_value="grok-login")
        monkeypatch.setattr(fluid_credentials, "_load_grok_access_token", load)
        data = await voice_preview.generate_subscription_preview("provider", "ara", SUPERGROK_MODEL)
        load.assert_awaited_once_with("provider")
    else:
        data = await voice_preview.generate_live_preview("xai-test-key", "ara", "grok-voice-latest")
    assert connections[0][0] == "wss://api.x.ai/v1/realtime?model=grok-voice-latest"
    expected = "grok-login" if subscription else "xai-test-key"
    assert connections[0][1]["additional_headers"] == {"Authorization": f"Bearer {expected}"}
    assert socket.sent[0]["session"]["voice"] == "ara"
    assert socket.sent[0]["session"]["tools"] == []
    assert socket.sent[0]["session"]["turn_detection"] == {"type": None}
    assert socket.sent[-1] == {"type": "response.create"}
    with wave.open(io.BytesIO(data)) as wav:
        assert (wav.getframerate(), wav.getnframes()) == (24000, 2400)
    assert voice_preview._active_previews == 0


def _login(monkeypatch, peer):
    from app.core import voice_codex_transport, voice_dependencies
    from app.core.provider import fluid_credentials
    monkeypatch.setattr(voice_dependencies, "availability", lambda: (True, None))
    monkeypatch.setattr(fluid_credentials, "_load_codex_access_token", AsyncMock(return_value=("login", "account")))
    monkeypatch.setattr(voice_codex_transport, "CodexPeer", lambda: peer)
    monkeypatch.setattr("app.core.http_client.get_http_client", lambda: None)


@pytest.mark.asyncio
async def test_subscription_peer_speaks_first_without_history_or_tools(monkeypatch):
    from app.core.voice_models import CODEX_12_MODEL
    peer = Socket([{"type": "session.output_audio.delta", "delta": "AAAAAA=="},
                   {"type": "session.started"}, {"type": "session.output_transcript.delta", "delta": "Hello"},
                   {"type": "session.output_audio.delta", "delta": base64.b64encode(b"\xff\x0f" * 2400).decode()},
                   {"type": "session.output_audio.delta", "delta": base64.b64encode(bytes(48000)).decode()}])
    peer.open, peer.close = AsyncMock(), AsyncMock()
    _login(monkeypatch, peer)
    audio = await voice_preview.generate_subscription_preview("provider", "juniper", CODEX_12_MODEL)
    _, token, account, session = peer.open.await_args.args
    assert (token, account, session["model"]) == ("login", "account", CODEX_12_MODEL)
    assert session["audio"]["output"]["voice"] == "juniper"
    assert "initial_items" not in session and "tools" not in session
    assert len(peer.sent) == 1 and "short sample" in peer.sent[0]["content"]
    with wave.open(io.BytesIO(audio)) as wav:
        assert (wav.getframerate(), wav.getnframes()) == (24000, 7200)
    peer.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_subscription_shares_capacity_and_closes_on_cancel(monkeypatch):
    from app.core.voice_models import CODEX_MODEL
    started = asyncio.Event()

    async def opening(*args):
        started.set()
        await asyncio.Future()

    peer = AsyncMock()
    peer.open.side_effect = opening
    _login(monkeypatch, peer)
    monkeypatch.setattr(voice_preview, "_active_previews", 1)
    task = asyncio.create_task(voice_preview.generate_subscription_preview("provider", "cove", CODEX_MODEL))
    await asyncio.wait_for(started.wait(), 2)
    with pytest.raises(voice_preview.HTTPException) as error:
        await voice_preview.generate_live_preview("api-key", "quartz")
    assert error.value.status_code == 429
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    peer.close.assert_awaited_once()
    assert voice_preview._active_previews == 1


@pytest.mark.asyncio
async def test_subscription_login_refusal_renews_but_does_not_retry(monkeypatch):
    from app.core import codex_token_refresh
    from app.core.voice_codex_transport import CodexCallRefused
    from app.core.voice_models import CODEX_MODEL
    peer = AsyncMock()
    peer.open.side_effect = CodexCallRefused(401)
    _login(monkeypatch, peer)
    refresh = AsyncMock(return_value=True)
    monkeypatch.setattr(codex_token_refresh, "refresh_on_401_once", refresh)
    with pytest.raises(ValueError, match="login was renewed"):
        await voice_preview.generate_subscription_preview("provider", "cove", CODEX_MODEL)
    refresh.assert_awaited_once_with("provider", stale_access_token="login")
    peer.open.assert_awaited_once()
    peer.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_supergrok_preview_rejects_wrong_voice_and_redacts_transport_errors(monkeypatch):
    from app.core.provider import fluid_credentials
    from app.core.voice_models import SUPERGROK_MODEL
    monkeypatch.setattr(fluid_credentials, "_load_grok_access_token", AsyncMock(return_value="private-login"))
    socket = Socket([])
    socket.recv = AsyncMock(return_value=json.dumps({"type": "session.updated", "session": {"voice": "eve"}}))
    monkeypatch.setattr(voice_preview, "connect", lambda *a, **kw: socket)
    with pytest.raises(ValueError, match="SuperGrok"):
        await voice_preview.generate_subscription_preview("provider", "ara", SUPERGROK_MODEL)
    assert len(socket.sent) == 1 and socket.sent[0]["session"]["voice"] == "ara"
    socket.recv.side_effect = ValueError("private-login")
    with pytest.raises(ValueError) as error:
        await voice_preview.generate_subscription_preview("provider", "ara", SUPERGROK_MODEL)
    assert "private-login" not in str(error.value)
    assert voice_preview._active_previews == 0

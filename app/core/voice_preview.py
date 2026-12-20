"""Short samples from the chosen voice engine, without a chat or microphone."""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import io
import json
import struct
import wave

from fastapi import HTTPException
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from app.core.voice_models import CODEX_MODELS, GROK_MODEL, LIVE_MODEL, LIVE_MODELS, SUPERGROK_MODEL
from app.core.voice_stream import live_opening_event, renew_subscription_login

_GREETING = "Hello! This is a short sample of my voice. What would you like to work on?"
_INSTRUCTIONS = ("You are demonstrating your voice. Speak only the requested short greeting in English, "
                 "then stay quiet. Do not delegate or take any actions.")

# Only two funded preview connections at once per process. No background queue.
_active_previews = 0


@asynccontextmanager
async def _preview_slot():
    global _active_previews
    if _active_previews >= 2:
        raise HTTPException(429, "Voice previews are busy. Try again in a moment.")
    _active_previews += 1
    try:
        async with asyncio.timeout(30):
            yield
    finally:
        _active_previews -= 1


async def generate_live_preview(api_key: str, voice: str, model: str = LIVE_MODEL) -> bytes:
    async with _preview_slot():
        if model == GROK_MODEL:
            return await _generate_grok(api_key, voice)
        if model not in LIVE_MODELS:
            raise ValueError("Choose an API-key voice engine.")
        return await _generate(api_key, voice, model)


async def generate_subscription_preview(provider_id: str, voice: str, model: str) -> bytes:
    """Use only the login selected and authorized by the voice route."""
    from app.core import codex_token_refresh, voice_dependencies, xai_token_refresh
    from app.core.provider.fluid_credentials import (
        ProviderCredentialError, _load_codex_access_token, _load_grok_access_token,
    )
    from app.core.voice_codex_transport import CodexCallRefused

    if model in CODEX_MODELS:
        label, refresh = "ChatGPT", codex_token_refresh.refresh_on_401_once
        from app.db.async_database import run_sync
        # The first check loads native libraries; keep that off the event loop.
        available, reason = await run_sync(voice_dependencies.availability)
        if not available:
            raise HTTPException(400, reason)
    elif model == SUPERGROK_MODEL:
        label, refresh = "SuperGrok", xai_token_refresh.refresh_on_401_once
    else:
        raise HTTPException(400, "Choose a subscription voice engine.")

    token = ""
    async with _preview_slot():
        try:
            if model in CODEX_MODELS:
                token, account = await _load_codex_access_token(provider_id)
                return await _generate_codex(token, account, voice, model)
            token = await _load_grok_access_token(provider_id)
            return await _generate_grok(token, voice)
        except ProviderCredentialError:
            raise HTTPException(400, f"Reconnect {label} in Settings > Providers.") from None
        except (CodexCallRefused, InvalidStatus) as exc:
            status = exc.status if isinstance(exc, CodexCallRefused) else exc.response.status_code
            if status == 401:
                renewed = await renew_subscription_login(
                    refresh, provider_id, token, label=label, session_id="voice-preview")
                if renewed:
                    raise ValueError(f"The {label} login was renewed. Play the sample again.") from None
                raise ValueError(f"Reconnect {label} in Settings > Providers.") from None
            raise ValueError(f"{label} refused the voice preview (HTTP {status}).") from None
        except TimeoutError:
            raise TimeoutError() from None
        except Exception:
            # Transport errors can include the request headers or provider payload.
            raise ValueError(f"{label} could not play this voice sample. Try again.") from None


async def _generate_codex(token: str, account: str | None, voice: str, model: str) -> bytes:
    from app.core.http_client import get_http_client
    from app.core.voice_codex_transport import CodexPeer, codex_session

    # A private peer with a silent input track. Never join the call registry,
    # send chat history, or process delegation requests.
    peer = CodexPeer()
    try:
        session = codex_session({"model": model, "voice": voice}, {"instructions": _INSTRUCTIONS}, [])
        await peer.open(get_http_client(), token, account, session)
        async for raw in peer:
            kind = json.loads(raw).get("type")
            if kind == "session.started":
                await peer.send(json.dumps(live_opening_event(_GREETING)))
                return await _live_sample(peer)
            if kind in ("error", "session.closed"):
                break
        raise ValueError("ChatGPT voice did not start.")
    finally:
        await peer.close()


async def _generate(api_key: str, voice: str, model: str = LIVE_MODEL) -> bytes:
    async with connect(
        "wss://api.openai.com/v1/live/sessions",
        additional_headers={"Authorization": f"Bearer {api_key}"},
        open_timeout=10, close_timeout=2, max_size=2_000_000,
    ) as ws:
        async def send(event):
            await ws.send(json.dumps(event))

        await send({"type": "session.start", "session": {
            "model": model,
            "instructions": _INSTRUCTIONS,
            "audio": {"format": {"type": "audio/pcm", "rate": 24000}, "output": {"voice": voice}},
            "delegation": {"type": "client"}, "input": [],
        }})
        event = json.loads(await asyncio.wait_for(ws.recv(), 10))
        if event.get("type") != "session.started":
            raise ValueError("GPT Live could not start this voice preview. Check the provider's model access.")
        opening = live_opening_event(_GREETING)
        await send(opening)

        async def silence():
            while True:
                await send({"type": "session.input_audio.append", "audio": base64.b64encode(bytes(3840)).decode()})
                await asyncio.sleep(.08)

        task = asyncio.create_task(silence())
        try:
            return await _live_sample(ws, opening["event_id"])
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            # Also closes on cancellation/disconnect, releasing billable time.
            try:
                await send({"type": "session.close"})
            except Exception:
                pass


async def _live_sample(ws, opening_id: str | None = None) -> bytes:
    audio = bytearray()
    last_sound = 0
    caption = False
    try:
        async with asyncio.timeout(14):
            async for raw in ws:
                event = json.loads(raw)
                kind = event.get("type")
                if kind in ("error", "session.error", "session.closed"):
                    raise ValueError("GPT Live rejected this voice preview. Check the provider's model access.")
                if opening_id and kind == "session.instructions.appended" and event.get("client_event_id") == opening_id:
                    await ws.send(json.dumps({"type": "session.commentary.append", "delegation_id": None,
                                              "content": "Begin the conversation now, following the instructions provided."}))
                elif kind == "session.output_transcript.delta":
                    caption = caption or bool(event.get("delta"))
                elif kind == "session.output_audio.delta":
                    frame = base64.b64decode(event.get("delta") or "", validate=True)
                    if len(frame) % 2 or len(audio) + len(frame) > 48_000 * 20:
                        raise ValueError("GPT Live returned invalid or oversized preview audio.")
                    audible = _audible(frame)
                    if audible or audio:
                        audio.extend(frame)
                    if audible:
                        last_sound = len(audio)
                    # Neither Live transport has an output-audio-done event.
                    if caption and last_sound and len(audio) - last_sound >= 48000:
                        break
    except TimeoutError:
        if not opening_id:  # Don't return a partial subscription sample.
            raise
    if not last_sound or not caption:
        raise ValueError("GPT Live did not return a spoken preview. Try again.")
    return _wav(audio[:last_sound + 9600])


def _audible(pcm: bytes | bytearray) -> bool:
    return any(abs(sample[0]) > 180 for sample in struct.iter_unpack("<h", pcm))


def _wav(audio: bytes | bytearray) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(24000)
        wav.writeframes(audio)
    return output.getvalue()


async def _generate_grok(bearer: str, voice: str) -> bytes:
    from app.core.voice_models import GROK_URL
    from app.core.voice_grok import grok_session
    from app.core.voice_options import validate_options

    async with connect(GROK_URL, additional_headers={"Authorization": f"Bearer {bearer}"},
                       open_timeout=10, close_timeout=2, max_size=2_000_000) as ws:
        session = grok_session({"voice": voice}, validate_options(GROK_MODEL, {}))
        session["session"].update({"tools": [], "turn_detection": {"type": None},
                                   "instructions": "Speak only the requested short greeting, then stay quiet."})
        await ws.send(json.dumps(session))
        while True:
            event = json.loads(await ws.recv())
            if event.get("type") == "error":
                raise ValueError("xAI rejected the voice preview settings.")
            if event.get("type") == "session.updated":
                # Only a named, different voice is a mismatch; xAI may not echo one.
                echoed = (event.get("session") or {}).get("voice")
                if isinstance(echoed, str) and echoed and echoed.casefold() != voice.casefold():
                    raise ValueError("xAI did not select the requested voice.")
                break
        await ws.send(json.dumps({"type": "conversation.item.create", "item": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text":
                "Say: " + _GREETING}],
        }}))
        await ws.send(json.dumps({"type": "response.create"}))
        audio = bytearray()
        async for raw in ws:
            event = json.loads(raw)
            if event.get("type") in ("response.output_audio.delta", "response.audio.delta"):
                frame = base64.b64decode(event.get("delta") or "", validate=True)
                if len(frame) % 2 or len(audio) + len(frame) > 48_000 * 20:
                    raise ValueError("xAI returned invalid or oversized preview audio.")
                audio.extend(frame)
            elif event.get("type") == "response.done":
                status = (event.get("response") or {}).get("status")
                if status in ("failed", "cancelled", "incomplete") or not _audible(audio):
                    raise ValueError("xAI returned no completed voice preview.")
                return _wav(audio)
            elif event.get("type") == "error":
                raise ValueError("xAI rejected the voice preview.")
        raise ValueError("xAI returned no preview audio.")

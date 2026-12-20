"""Codex WebRTC transport for ChatGPT voice; subscription credentials stay server-side.

Wire contract: openai/codex 430a16799d90e296fb27b1e94f206023902b7e56,
realtime_call.rs and methods_frameless_bidi.rs. Never log upstream bodies,
headers, SDP, bearer tokens or account identifiers. No automatic retry after
failures; only the shared, bounded session-renewal path may create a new call.
"""
from __future__ import annotations

import asyncio
import base64
from collections import deque
from fractions import Fraction
import json
import math

from app.core.voice_models import CODEX_MODEL, CODEX_MODELS


class CodexCallRefused(ValueError):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"ChatGPT voice refused call creation (HTTP {status}).")


class CodexPeerClosed(Exception):
    """A send raced with the provider ending its session."""


CALL_URL = "https://chatgpt.com/backend-api/codex/realtime/calls?intent=quicksilver&architecture=avas"


def codex_session(config: dict, options: dict, history: list[dict]) -> dict:
    from app.core.voice_prompts import LIVE_INSTRUCTIONS
    # The bound engine's own id goes upstream: never another version's, never
    # an arbitrary id. A binding without a model predates 1.2 and is 1.1.
    model = config.get("model") or CODEX_MODEL
    if model not in CODEX_MODELS:
        raise ValueError("Not a ChatGPT subscription voice engine.")
    session = {"model": model, "instructions": options.get("instructions") or LIVE_INSTRUCTIONS,
               "audio": {"output": {"voice": config["voice"]}}, "delegation": {"type": "client"}}
    if history:
        session["initial_items"] = [
            {"type": "message", "role": item["role"], "content": [
                {"type": "output_text" if item["role"] == "assistant" else "input_text", "text": part["text"]}
                for part in item.get("content", []) if isinstance(part.get("text"), str)]}
            for item in history if item.get("role") in ("user", "assistant", "developer")]
    return session


def incoming_event(event: dict) -> dict | None:
    kind = event.get("type")
    if kind in ("error", "session.error"):
        return {"type": "error", "error": {"message": "ChatGPT voice rejected the session or event."}}
    if kind in ("session.started", "session.updated"):
        result = {"type": kind}
        session = event.get("session")
        expiry = session.get("expires_at") if isinstance(session, dict) else None
        # The pinned Codex parser consumes only id/instructions, not an expiry.
        # Preserve a reported expiry if present, without exposing other metadata.
        if isinstance(expiry, (int, float)) and not isinstance(expiry, bool) and math.isfinite(expiry):
            result["session"] = {"expires_at": expiry}
        return result
    if kind == "session.closed":
        session = event.get("session")
        reason = event.get("reason") or (session.get("reason") if isinstance(session, dict) else None)
        # Never relay arbitrary upstream reason text or retry a rejected session.
        safe_reason = reason if reason in ("expired", "connection_lost") else "other" if reason else "closed"
        return {"type": kind, "reason": safe_reason}
    if kind in ("input_transcript.added", "output_transcript.added"):
        return {"type": "session.input_transcript.delta" if kind.startswith("input") else "session.output_transcript.delta",
                "delta": (event.get("item") or {}).get("text") or ""}
    if kind == "delegation.created":
        item = event.get("item") or {}
        if item.get("type") == "delegation" and item.get("target") == "client" and item.get("id"):
            return {"type": "session.delegation.created", "delegation": {"id": item["id"]}}
    return None


def outgoing_event(event: dict) -> dict | None:
    kind = event.get("type")
    if kind in ("session.commentary.append", "session.thinking.append", "session.instructions.append"):
        did = event.get("delegation_id")
        result = {"type": "delegation.context.append" if did else "session.context.append",
                  "channel": "commentary" if kind == "session.thinking.append" else "speakable",
                  "content": [{"type": "input_text", "text": event["content"]}]}
        if did:
            result["delegation_item_id"] = did
        return result
    return None


class CodexPeer:
    """Bounded PCM/media + JSON event adapter for the existing VoiceStream."""
    label = "ChatGPT voice"  # Names the provider in the generic transport errors.

    def __init__(self):
        self.pc = None
        self.channel = None
        self.audio_tasks = set()
        self.events = asyncio.Queue(maxsize=128)
        self.closed = False
        self.failed = False
        self.ended = False
        self.feed_audio = None

    def make_peer(self):
        # Lazy import: the supported API-key transports do not depend on aiortc.
        from app.core.voice_dependencies import load_native
        native, media = load_native()
        AudioStreamTrack, RTCConfiguration = native.AudioStreamTrack, native.RTCConfiguration
        RTCPeerConnection, RTCSessionDescription = native.RTCPeerConnection, native.RTCSessionDescription
        AudioFrame = media.AudioFrame
        frames = deque(maxlen=50)  # At most one second of caller audio.
        pending = bytearray()

        class Microphone(AudioStreamTrack):
            samples = 0
            async def recv(self):
                await super().recv()  # Pace at 20 ms, including silence while muted.
                frame = AudioFrame(format="s16", layout="mono", samples=480)
                frame.sample_rate, frame.time_base = 24000, Fraction(1, 24000)
                frame.pts = self.samples
                self.samples += 480
                frame.planes[0].update(frames.popleft() if frames else bytes(960))
                return frame

        def feed(audio):
            pending.extend(audio)
            while len(pending) >= 960:
                frames.append(bytes(pending[:960]))
                del pending[:960]
        pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        pc.addTrack(Microphone())
        return pc, feed, lambda sdp: RTCSessionDescription(sdp=sdp, type="answer")

    def enqueue(self, event):
        if self.closed or self.failed or self.ended:
            return
        if self.events.full():
            # Never silently drop a handoff or error. End a stalled call instead.
            self.failed = True
            while not self.events.empty():
                self.events.get_nowait()
            event = {"type": "error", "error": {"message": f"{self.label} event backlog exceeded."}}
        self.events.put_nowait(json.dumps(event))
        if event.get("type") == "session.closed":
            self.ended = True

    def connection_ended(self):
        # WebRTC/data-channel closes have no provider reason. The stream decides
        # whether the session was old enough to look like expiry, never an error.
        self.enqueue({"type": "session.closed", "reason": "connection_lost"})

    async def receive_audio(self, track):
        from av import AudioResampler
        from aiortc.mediastreams import MediaStreamError
        resampler = AudioResampler(format="s16", layout="mono", rate=24000)
        try:
            while not self.closed:
                for frame in resampler.resample(await track.recv()):
                    audio = bytes(frame.planes[0])[:frame.samples * 2]
                    self.enqueue({"type": "session.output_audio.delta", "delta": base64.b64encode(audio).decode()})
        except MediaStreamError:
            return
        except Exception:
            self.enqueue({"type": "error", "error": {"message": f"{self.label} audio transport failed."}})

    async def open(self, client, token: str, account_id: str | None, session: dict):
        if self.closed:
            raise ValueError("ChatGPT voice connection is closed.")
        self.pc, self.feed_audio, answer = self.make_peer()
        self.channel = self.pc.createDataChannel("oai-events")

        @self.channel.on("message")
        def message(raw):
            try:
                payload = json.loads(raw)
                event = incoming_event(payload) if isinstance(payload, dict) else None
            except (ValueError, TypeError, AttributeError):
                event = {"type": "error", "error": {"message": "Invalid ChatGPT voice event."}}
            if event:
                self.enqueue(event)

        @self.channel.on("close")
        def channel_closed():
            self.connection_ended()

        @self.pc.on("track")
        def track_received(track):
            if track.kind == "audio":
                task = asyncio.create_task(self.receive_audio(track))
                self.audio_tasks.add(task)
                task.add_done_callback(self.audio_tasks.discard)

        @self.pc.on("connectionstatechange")
        async def connection_changed():
            if self.pc.connectionState in ("failed", "closed") and not self.closed:
                self.connection_ended()

        try:
            await self.pc.setLocalDescription(await self.pc.createOffer())
            if self.closed:
                raise ValueError("ChatGPT voice connection is closed.")
            headers = {"Authorization": "Bearer " + token, "originator": "codex_cli_rs", "OpenAI-Alpha": "quicksilver=v2"}
            if account_id:
                headers["ChatGPT-Account-Id"] = account_id
            response = await client.post(CALL_URL, headers=headers,
                                         json={"sdp": self.pc.localDescription.sdp, "session": session},
                                         follow_redirects=False, timeout=20)
            if self.closed:
                raise ValueError("ChatGPT voice connection is closed.")
            if response.status_code != 201:
                raise CodexCallRefused(response.status_code)
            await self.pc.setRemoteDescription(answer(response.text))
            if self.closed:
                raise ValueError("ChatGPT voice connection is closed.")
        except BaseException:
            await self.close()
            raise

    async def send(self, raw):
        if self.closed or self.ended or self.channel.readyState != "open":
            self.connection_ended()
            raise CodexPeerClosed()
        event = json.loads(raw)
        if event.get("type") == "session.input_audio.append":
            self.feed_audio(base64.b64decode(event["audio"], validate=True))
        else:
            from app.core.voice_progress import split_bytes
            # Codex caps each context append at 500 UTF-8 bytes.
            for chunk in split_bytes(event.get("content", ""), 500):
                wire = outgoing_event({**event, "content": chunk})
                if wire:
                    self.channel.send(json.dumps(wire))

    async def recv(self):
        return await self.events.get()

    def __aiter__(self):
        return self

    async def __anext__(self):
        raw = await self.recv()
        if raw is None:
            raise StopAsyncIteration
        return raw

    async def close(self):
        # A startup await can finish after hangup. Always close any held peer,
        # even when another close has already marked this adapter closed.
        self.closed = True
        for task in tuple(self.audio_tasks):
            task.cancel()
        await asyncio.gather(*self.audio_tasks, return_exceptions=True)
        if self.pc:
            await self.pc.close()
        if self.events.full():
            self.events.get_nowait()
        self.events.put_nowait(None)

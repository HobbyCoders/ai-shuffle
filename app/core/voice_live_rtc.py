"""GPT-Live-1.2 on an OpenAI API key over WebRTC: duplex audio plus live video input.

Wire contract (OpenAI "Voice over WebRTC" guide, Live API): the server POSTs
``{"session": ..., "transport": {"type": "webrtc", "sdp": <offer>}}`` to
``/v1/live/sessions`` with the funding API key; HTTP 201 carries the answer at
``transport.sdp``. That request starts the session: no ``session.start`` is
sent. The ``oai-events`` data channel (created before the offer) carries the
same JSON session events as the Live socket, unchanged in both directions,
except audio, which rides the media tracks; ``audio.format`` is omitted.

The offer negotiates microphone audio and a ``sendonly`` H.264 video
transceiver together, so video is ready before anyone shares, but no video
frame is sent until the caller shares (``attach_video``). Stopping detaches the
track; sharing again reuses the same session and sender.

The browser leg is unchanged: PCM over the call's audio socket, plus the video
messages of :mod:`app.core.voice_video`. Credentials, SDP and media never reach
the browser or the log. Used only where the optional WebRTC runtime is present
(:func:`stream_class`); elsewhere GPT-Live-1.2 keeps the plain socket.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time

from app.core.voice_codex_transport import CodexPeer, CodexPeerClosed
from app.core.voice_models import LIVE_12_MODEL
from app.core.voice_stream import (
    VoiceReconnectRefused,
    VoiceStream,
    live_greeting_event,
    live_session_config,
)
from app.core.voice_video import VideoChannel

logger = logging.getLogger(__name__)
# Bounds on what the provider may send back before it is parsed.
MAX_ANSWER_BYTES = 256_000
MAX_EVENT_BYTES = 1_000_000
START_TIMEOUT_S = 20


class LiveRtcRefused(ValueError):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"GPT Live refused the WebRTC session (HTTP {status}).")


def rtc_session_config(config: dict, history: list[dict]) -> dict:
    """The Live session config without ``audio.format``: SDP negotiates audio."""
    session = live_session_config(config, history)
    session["audio"] = {key: value for key, value in session["audio"].items() if key != "format"}
    return session


def video_accepted(sdp: str) -> bool:
    """The answer takes our H.264 video: an open ``m=video`` the far end receives."""
    for section in re.split(r"\r?\n(?=m=)", sdp):
        if not section.startswith("m=video"):
            continue
        lines = section.splitlines()
        fields = lines[0].split()
        if len(fields) < 2 or fields[1] == "0":
            return False
        if any(line.strip() in ("a=inactive", "a=sendonly") for line in lines):
            return False
        return any(line.startswith("a=rtpmap:") and "H264/" in line.upper() for line in lines)
    return False


class LiveRtcPeer(CodexPeer):
    """The Live API's WebRTC session, shaped like the Live socket for VoiceStream."""
    label = "GPT Live"

    def __init__(self, url: str):
        super().__init__()
        self.url = url
        self.video = None
        self.video_ready = False
        self.feed = None  # One outgoing video track for this session's life.

    def make_peer(self):
        pc, feed, answer = super().make_peer()
        from aiortc import RTCRtpSender
        # Negotiated before the offer, as the guide requires; nothing is sent yet.
        self.video = pc.addTransceiver("video", direction="sendonly")
        self.video.setCodecPreferences([
            codec for codec in RTCRtpSender.getCapabilities("video").codecs
            if codec.mimeType.lower() in ("video/h264", "video/rtx")])
        return pc, feed, answer

    async def open(self, client, api_key: str, session: dict):
        if self.closed:
            raise ValueError("GPT Live connection is closed.")
        self.pc, self.feed_audio, answer = self.make_peer()
        self.channel = self.pc.createDataChannel("oai-events")

        @self.channel.on("message")
        def message(raw):
            # The Live socket's own events, passed on unchanged; never mapped.
            if not isinstance(raw, str) or len(raw) > MAX_EVENT_BYTES:
                self.enqueue({"type": "error", "error": {"message": "Invalid GPT Live event."}})
                return
            try:
                event = json.loads(raw)
            except ValueError:
                event = None
            if not isinstance(event, dict):
                self.enqueue({"type": "error", "error": {"message": "Invalid GPT Live event."}})
                return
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
                raise ValueError("GPT Live connection is closed.")
            response = await client.post(
                self.url, headers={"Authorization": "Bearer " + api_key},
                json={"session": session, "transport": {"type": "webrtc", "sdp": self.pc.localDescription.sdp}},
                follow_redirects=False, timeout=START_TIMEOUT_S)
            if self.closed:
                raise ValueError("GPT Live connection is closed.")
            if response.status_code != 201:
                raise LiveRtcRefused(response.status_code)
            if len(response.content) > MAX_ANSWER_BYTES:
                raise ValueError("GPT Live sent an oversized answer.")
            transport = (response.json() or {}).get("transport") or {}
            sdp = transport.get("sdp") if isinstance(transport, dict) else None
            if not isinstance(sdp, str) or not sdp.startswith("v=0"):
                raise ValueError("GPT Live sent no WebRTC answer.")
            await self.pc.setRemoteDescription(answer(sdp))
            if self.closed:
                raise ValueError("GPT Live connection is closed.")
            self.video_ready = video_accepted(sdp) and self.video.currentDirection == "sendonly"
        except BaseException:
            await self.close()
            raise

    async def send(self, raw):
        if self.closed or self.ended or self.channel.readyState != "open":
            self.connection_ended()
            raise CodexPeerClosed()
        event = json.loads(raw)
        kind = event.get("type")
        if kind == "session.input_audio.append":
            import base64
            self.feed_audio(base64.b64decode(event["audio"], validate=True))
        elif kind != "session.start":  # The POST started this session.
            self.channel.send(raw)

    def push_video(self, frame) -> None:
        """The latest shared picture; sent only while attached."""
        if not self.video_ready or self.closed:
            raise ValueError("Video is not negotiated.")
        if self.feed is None:
            from app.core.voice_video import video_feed
            self.feed = video_feed()
        self.feed.put(frame)

    def attach_video(self) -> None:
        if not self.video_ready or self.closed or self.feed is None:
            raise ValueError("Video is not negotiated.")
        self.video.sender.replaceTrack(self.feed)
        # A source shared again at the same size reuses the encoder: start on
        # a keyframe so the provider can decode the first picture.
        keyframe = getattr(self.video.sender, "_send_keyframe", None)
        if callable(keyframe):
            keyframe()

    def detach_video(self) -> None:
        # Pause before detaching: a sender waiting in recv() gets nothing more.
        if self.feed is not None:
            self.feed.pause()
        if self.video is not None:
            self.video.sender.replaceTrack(None)

    async def close(self):
        self.video_ready = False
        if self.feed is not None:
            self.feed.stop()
        await super().close()


class LiveRtcVoiceStream(VoiceStream):
    """GPT-Live-1.2 calls on an API key, over WebRTC with live video input."""
    provider_label = "GPT Live (WebRTC)"
    # The provider's track streams Opus-decoded quiet between replies.
    output_carries_silence = True
    START_FAILED = "GPT Live could not start. Try the call again."

    def __init__(self, *args, rtc_url: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.rtc_url = rtc_url
        self.video = VideoChannel(self)

    async def open_upstream(self):
        return LiveRtcPeer(self.rtc_url)

    async def connect_provider(self):
        # A renewal or reconnect is a new WebRTC session on the same key.
        return LiveRtcPeer(self.rtc_url)

    async def send(self, event: dict):
        try:
            await super().send(event)
        except CodexPeerClosed:
            self.revoke_control()
            self.hold(event)  # The reader sees the same end and restores the call.

    async def start_live(self, history: list[dict]) -> None:
        from app.core.http_client import get_http_client
        session = rtc_session_config(self.config, history)
        if self.config.get("conversation_surface"):
            from app.core.voice_bridge import conversation_instructions
            from app.db import database
            from app.db.async_database import run_sync
            row = await run_sync(database.get_session, self.session_id)
            session["instructions"] += "\n\n" + await run_sync(conversation_instructions, row, self.lease is not None)
        self.expires_at = None
        self.opening_event_id = None
        try:
            async with asyncio.timeout(START_TIMEOUT_S):
                await self.upstream.open(get_http_client(), self.api_key, session)
                pending = []
                while True:
                    event = json.loads(await self.upstream.recv())
                    kind = event.get("type")
                    if kind in ("error", "session.error"):
                        raise ValueError("GPT Live rejected the session.")
                    if kind == "session.closed":
                        raise ValueError("GPT Live ended before starting.")
                    if kind == "session.started":
                        expires = (event.get("session") or {}).get("expires_at")
                        if isinstance(expires, (int, float)) and not isinstance(expires, bool):
                            self.expires_at = float(expires)
                        break
                    pending.append(event)
                    if len(pending) > 128:
                        raise ValueError("GPT Live did not start.")
                for event in pending:
                    self.upstream.enqueue(event)
        except asyncio.CancelledError:
            raise
        except LiveRtcRefused as exc:
            # No retry against a definite refusal; never echo provider text.
            if exc.status in (401, 403, 429):
                raise VoiceReconnectRefused(self.START_FAILED) from None
            raise ValueError(self.START_FAILED) from None
        except Exception:  # noqa: BLE001 - HTTP/ICE errors can carry request details: name nothing
            raise ValueError(self.START_FAILED) from None
        logger.info("Voice %s: GPT Live WebRTC session started (video %s, expires in %s s)", self.session_id,
                    "negotiated" if self.upstream.video_ready else "not accepted",
                    int(self.expires_at - time.time()) if self.expires_at else "unknown")
        self.session_started_at = time.monotonic()
        self.heard_this_session = False
        self.unheard_voiced_s = 0.0
        self.deaf.clear()
        note = await self.greeting(history)
        if note:
            event = live_greeting_event(note)
            self.opening_event_id = event["event_id"]
            await self.send(event)


async def stream_class(config: dict):
    """The stream for an API-key GPT-Live-1.2 call: WebRTC when it can run here.

    Decided before any provider request, never as a fallback after one: a
    failed WebRTC start ends the call instead of starting a second billed
    session on the socket. No installer runs on this path.
    """
    from app.core.voice_endpoints import live_rtc_url
    if config.get("model") != LIVE_12_MODEL:
        return VoiceStream, {}
    url = live_rtc_url()
    if url is None:
        return VoiceStream, {}
    from app.core.voice_dependencies import availability
    available, _ = await asyncio.to_thread(availability)
    if not available or not await asyncio.to_thread(h264_encoder_available):
        return VoiceStream, {}
    return LiveRtcVoiceStream, {"rtc_url": url}


def h264_encoder_available() -> bool:
    try:
        import av
        av.codec.Codec("libx264", "w")
        av.codec.Codec("mjpeg", "r")
    except Exception:  # noqa: BLE001 - any failure means no video encoder here
        return False
    return True

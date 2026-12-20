"""GPT-Live-1.2 over WebRTC, end to end on real aiortc peers, offline.

The app's :class:`LiveRtcVoiceStream` posts its offer to the dev loop's fake
answerer (``scripts.devloop.fake_voice_rtc``), a real aiortc peer on loopback
HTTP. Audio flows both ways on media tracks, the ``oai-events`` channel carries
Live JSON events, and the browser's JPEG frames reach the far end as decoded
H.264 pictures whose fingerprints change with the picture and the source.
Skipped where the optional WebRTC runtime is not installed.
"""
from __future__ import annotations

import asyncio
import base64
import json
import time
from fractions import Fraction
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("aiortc")
av = pytest.importorskip("av")

from app.core import http_client, voice_stream
from app.core.voice_live_rtc import LiveRtcVoiceStream, h264_encoder_available
from scripts.devloop.fake_voice import FakeVoice, tone

pytestmark = pytest.mark.skipif(not h264_encoder_available(), reason="no H.264 encoder in this PyAV build")


def jpeg(width: int, height: int, split: str) -> str:
    """A synthetic two-tone JPEG, split left/right or top/bottom, as base64."""
    frame = av.VideoFrame(width, height, "yuvj420p")
    luma = frame.planes[0]
    rows = []
    for row in range(height):
        if split == "vertical":
            line = bytes([30]) * (width // 2) + bytes([220]) * (width - width // 2)
        else:
            line = bytes([30 if row < height // 2 else 220]) * width
        rows.append(line.ljust(luma.line_size, b"\0"))
    luma.update(b"".join(rows))
    for plane in frame.planes[1:]:
        plane.update(bytes([128]) * plane.buffer_size)
    codec = av.CodecContext.create("mjpeg", "w")
    codec.width, codec.height, codec.pix_fmt = width, height, "yuvj420p"
    codec.time_base = Fraction(1, 25)
    packets = list(codec.encode(frame)) + list(codec.encode(None))
    return base64.b64encode(bytes(packets[0])).decode()


async def until(predicate, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return predicate()


def kinds(fake, kind):
    return [entry for entry in fake.since(0) if entry["kind"] == kind]


@pytest.mark.asyncio
async def test_duplex_audio_and_h264_video_reach_the_live_answerer(monkeypatch, tmp_path):
    fake = FakeVoice(log_path=tmp_path / "fake-voice.jsonl")
    client = __import__("httpx").AsyncClient()
    monkeypatch.setattr(http_client, "get_http_client", lambda: client)
    websocket = AsyncMock()
    events = []
    websocket.send_json.side_effect = lambda event: events.append(event)
    call = LiveRtcVoiceStream(websocket, {"id": "chat-rtc"}, {
        "model": "gpt-live-1.2", "voice": "marin", "provider_id": "prov", "greet": False,
    }, "test-only-key", 5, rtc_url=fake.rtc_url + "/v1/live/sessions")
    reader = None
    try:
        assert fake.rtc_url
        call.upstream = await call.open_upstream()
        await call.start_live([])
        assert call.upstream.video_ready
        reader = asyncio.create_task(call.receive_upstream())

        start = kinds(fake, "session.start")
        assert len(start) == 1
        assert start[0]["transport"] == "webrtc" and start[0]["model"] == "gpt-live-1.2"
        assert start[0]["audio_format"] is False and start[0]["video_offered"] is True
        assert next(e for e in kinds(fake, "session.open") if e.get("transport") == "webrtc")["bearer"] is True

        # Caller audio on the track; the fake hears speech-level PCM.
        voiced = tone(0.02)
        for _ in range(40):
            await call.receive_pcm(voiced)
            await asyncio.sleep(0.02)
        assert await until(lambda: kinds(fake, "audio"))
        # A spoken note goes over oai-events unchanged; the fake's speech comes back on the track.
        await call.send({"type": "session.commentary.append", "delegation_id": None, "content": "Hello there."})
        assert await until(lambda: any(sent.args[0].count(0) != len(sent.args[0])
                                       for sent in websocket.send_bytes.call_args_list))
        assert [e["text"] for e in kinds(fake, "note") if e["channel"] == "speak"] == ["Hello there."]

        await call.video.announce()
        assert events[-1] == {"type": "video", "state": "available", "mode": "native"}

        async def share(source, frame, count=8):
            await call.receive_text(json.dumps({"type": "video.start", "source": source}))
            for _ in range(count):
                await call.receive_text(json.dumps({"type": "video.frame", "data": frame}))
                await asyncio.sleep(0.2)

        await share("camera", jpeg(640, 480, "vertical"))
        assert {"type": "video", "state": "sharing", "source": "camera", "mode": "native"} in events
        assert await until(lambda: (fake.video_stats() or [{}])[0].get("width") == 640)
        first = fake.video_stats()[0]["fingerprint"]
        notes = [e["text"] for e in kinds(fake, "note") if e["channel"] == "instruction"]
        assert any("sharing their camera" in text for text in notes)

        await call.receive_text(json.dumps({"type": "video.stop"}))
        assert events[-1] == {"type": "video", "state": "stopped", "source": "camera"}
        await asyncio.sleep(1.5)
        stopped_at = fake.video_stats()[0]["frames"]
        await asyncio.sleep(1.5)
        assert fake.video_stats()[0]["frames"] == stopped_at  # Detached: nothing more is sent.

        # Another source on the same session and sender, no new offer.
        await share("screen", jpeg(1280, 720, "horizontal"))
        assert await until(lambda: fake.video_stats()[0]["width"] == 1280), (events[-4:], fake.video_stats())
        stats = fake.video_stats()
        assert len(stats) == 1 and stats[0]["fingerprint"] != first and stats[0]["frames"] > stopped_at
        assert len(kinds(fake, "session.start")) == 1
        assert {"type": "video", "state": "sharing", "source": "screen", "mode": "native"} in events
        # Never Codex shapes, never session.start or audio appends on the channel.
        assert not kinds(fake, "rtc.unexpected_event") and not kinds(fake, "unknown_event")
        # Nothing about the pictures beyond fingerprints reaches the fake's log.
        assert all(set(e) <= {"seq", "ts", "kind", "session", "dialect", "frames", "width", "height", "fingerprint"}
                   for e in kinds(fake, "video.frame"))

        # The reply is over; the track keeps streaming Opus-decoded quiet.
        # Every frame still reaches the browser, but only the speech counted
        # as the voice talking, so the deaf-session watchdog can run (#1824).
        frames = call.out_frames
        assert await until(lambda: call.out_frames > frames + 25)
        assert call.last_audible_out_at is not None
        assert call.last_out_at - call.last_audible_out_at > voice_stream.PROVIDER_DEAF_OUTPUT_QUIET_S
    finally:
        if reader is not None:
            reader.cancel()
        call.video.close()
        await call.close()
        await client.aclose()
        fake.close()

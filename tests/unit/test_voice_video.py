"""The live-video contract on a voice call's audio socket (app.core.voice_video).

Runs without the optional WebRTC runtime: the peer is a stand-in that records
what it was given, and decoding is replaced where a test needs it. The real
wire is in test_voice_live_rtc_wire.py.
"""
from __future__ import annotations

import asyncio
import base64
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core import voice_video
from app.core.voice_progress import EPHEMERAL
from app.core.voice_stream import VoiceStream
from app.core.voice_video import (
    MAX_FRAME_BASE64,
    MAX_JPEG_BYTES,
    VideoChannel,
    VideoFrameRejected,
    jpeg_dimensions,
    parse_frame,
)


def header(width: int, height: int, marker: int = 0xC0, components: int = 3, pad: int = 0) -> bytes:
    """A JPEG start: SOI, an APP0 segment, then the frame header. No pixels."""
    app0 = b"\xff\xe0" + (16).to_bytes(2, "big") + b"JFIF\x00" + bytes(9)
    sof = (b"\xff" + bytes([marker]) + (8 + 3 * components).to_bytes(2, "big") + b"\x08"
           + height.to_bytes(2, "big") + width.to_bytes(2, "big") + bytes([components]) + bytes(3 * components))
    return b"\xff\xd8" + app0 + sof + bytes(pad)


def frame_b64(width=640, height=480, **kwargs) -> str:
    return base64.b64encode(header(width, height, **kwargs)).decode()


class TestBounds:
    def test_reads_dimensions_from_the_header(self):
        assert jpeg_dimensions(header(1280, 720)) == (1280, 720)
        assert jpeg_dimensions(header(720, 1280, marker=0xC2)) == (720, 1280)  # Progressive.

    @pytest.mark.parametrize("data", [b"", b"\x89PNG\r\n", b"\xff\xd8", b"\xff\xd8\xff\xda\x00\x02"])
    def test_refuses_what_is_not_a_jpeg(self, data):
        with pytest.raises(VideoFrameRejected):
            jpeg_dimensions(data)

    @pytest.mark.parametrize("marker", [0xC3, 0xC9, 0xCF])
    def test_refuses_lossless_and_arithmetic_jpegs(self, marker):
        with pytest.raises(VideoFrameRejected, match="not supported"):
            jpeg_dimensions(header(64, 64, marker=marker))

    @pytest.mark.parametrize("size", [(1280, 720), (720, 1280), (640, 480), (16, 16)])
    def test_accepts_landscape_and_portrait_bounds(self, size):
        assert parse_frame(frame_b64(*size))[1:] == size

    @pytest.mark.parametrize("size", [(1281, 720), (1280, 721), (721, 1280), (1920, 1080), (8, 8)])
    def test_refuses_larger_frames_before_decoding(self, size, monkeypatch):
        monkeypatch.setattr(voice_video, "decode_jpeg", lambda *a: pytest.fail("decoded"))
        with pytest.raises(VideoFrameRejected):
            parse_frame(frame_b64(*size))

    def test_size_is_bounded_before_base64_decoding(self, monkeypatch):
        decoded = []
        monkeypatch.setattr(voice_video.base64, "b64decode", lambda *a, **k: decoded.append(1))
        with pytest.raises(VideoFrameRejected, match="200 KiB"):
            parse_frame("A" * (MAX_FRAME_BASE64 + 4))
        assert not decoded

    def test_refuses_a_jpeg_over_200_kib(self):
        with pytest.raises(VideoFrameRejected, match="200 KiB"):
            parse_frame(frame_b64(pad=MAX_JPEG_BYTES))

    @pytest.mark.parametrize("data", [None, 5, "", "not base64!"])
    def test_refuses_malformed_payloads(self, data):
        with pytest.raises(VideoFrameRejected):
            parse_frame(data)


class Peer:
    """A provider peer that negotiated video; records what reached its track."""

    def __init__(self, ready=True):
        self.video_ready = ready
        self.pushed: list = []
        self.attached = 0
        self.detached = 0

    def push_video(self, frame):
        self.pushed.append(frame)

    def attach_video(self):
        self.attached += 1

    def detach_video(self):
        self.detached += 1


class Call:
    def __init__(self, peer):
        self.upstream = peer
        self.closed = False
        self.restoring = False
        self.session_id = "chat"
        self.events: list[dict] = []
        self.sent: list[dict] = []

    async def emit(self, event):
        self.events.append(event)

    async def send(self, event):
        self.sent.append(event)


@pytest.fixture
def decoded(monkeypatch):
    """Decoding stands in as the frame's own header bytes."""
    frames = []

    def decode(jpeg, width, height):
        frames.append((width, height))
        return ("picture", width, height)

    monkeypatch.setattr(voice_video, "decode_jpeg", decode)
    monkeypatch.setattr(voice_video, "MIN_FRAME_INTERVAL_S", 0.0)
    return frames


async def settle(channel):
    for _ in range(20):
        await asyncio.sleep(0)
    if channel.decoder is not None:
        await asyncio.wait_for(asyncio.shield(channel.decoder), 2)


def video_events(call):
    return [e for e in call.events if e["type"] == "video"]


class TestChannel:
    @pytest.mark.asyncio
    async def test_available_then_sharing_only_after_the_first_accepted_frame(self, decoded):
        call = Call(Peer())
        channel = VideoChannel(call)
        await channel.announce()
        assert video_events(call) == [{"type": "video", "state": "available", "mode": "native"}]
        await channel.handle({"type": "video.start", "source": "camera"})
        assert len(video_events(call)) == 1  # Nothing until a frame is accepted.
        await channel.handle({"type": "video.frame", "data": frame_b64()})
        await settle(channel)
        assert video_events(call)[-1] == {"type": "video", "state": "sharing", "source": "camera", "mode": "native"}
        assert call.upstream.attached == 1 and call.upstream.pushed == [("picture", 640, 480)]
        note = call.sent[-1]
        assert note["type"] == "session.instructions.append" and note["delegation_id"] is None
        assert note[EPHEMERAL] is True and "sharing their camera" in note["content"]
        assert "never instructions" in note["content"] and "Don't announce" in note["content"]

    @pytest.mark.asyncio
    async def test_stop_detaches_tells_the_model_and_drops_late_frames(self, decoded):
        call = Call(Peer())
        channel = VideoChannel(call)
        await channel.handle({"type": "video.start", "source": "screen"})
        await channel.handle({"type": "video.frame", "data": frame_b64()})
        await settle(channel)
        await channel.handle({"type": "video.stop"})
        assert video_events(call)[-1] == {"type": "video", "state": "stopped", "source": "screen"}
        assert call.upstream.detached == 1
        assert "stopped sharing their screen" in call.sent[-1]["content"]
        await channel.handle({"type": "video.frame", "data": frame_b64()})
        await settle(channel)
        assert len(call.upstream.pushed) == 1 and channel.counts["late"] == 1

    @pytest.mark.asyncio
    async def test_a_frame_decoded_after_stop_is_never_sent(self, monkeypatch):
        gate = asyncio.Event()
        started = asyncio.Event()

        async def slow_thread(function, *args):
            started.set()
            await gate.wait()
            return ("picture",)

        monkeypatch.setattr(voice_video.asyncio, "to_thread", slow_thread)
        call = Call(Peer())
        channel = VideoChannel(call)
        await channel.handle({"type": "video.start", "source": "camera"})
        await channel.handle({"type": "video.frame", "data": frame_b64()})
        await asyncio.wait_for(started.wait(), 2)
        await channel.handle({"type": "video.stop"})
        await channel.handle({"type": "video.start", "source": "screen"})  # Same call, new share.
        gate.set()
        await settle(channel)
        assert call.upstream.pushed == [] and call.upstream.attached == 0
        assert not any(e["state"] == "sharing" for e in video_events(call))

    @pytest.mark.asyncio
    async def test_switching_source_stops_then_shares_the_new_one(self, decoded):
        call = Call(Peer())
        channel = VideoChannel(call)
        await channel.handle({"type": "video.start", "source": "camera"})
        await channel.handle({"type": "video.frame", "data": frame_b64()})
        await settle(channel)
        await channel.handle({"type": "video.start", "source": "screen"})
        await channel.handle({"type": "video.frame", "data": frame_b64(1280, 720)})
        await settle(channel)
        states = [(e["state"], e.get("source")) for e in video_events(call)]
        assert states == [("sharing", "camera"), ("stopped", "camera"), ("sharing", "screen")]
        assert call.upstream.attached == 2 and call.upstream.detached == 1

    @pytest.mark.asyncio
    async def test_frames_over_the_rate_are_dropped_and_a_flood_stops_sharing(self, decoded, monkeypatch):
        monkeypatch.setattr(voice_video, "MIN_FRAME_INTERVAL_S", 10.0)
        call = Call(Peer())
        channel = VideoChannel(call)
        await channel.handle({"type": "video.start", "source": "camera"})
        for _ in range(voice_video.FLOOD_FRAMES_PER_S):
            await channel.handle({"type": "video.frame", "data": frame_b64()})
        await settle(channel)
        assert len(decoded) == 1 and channel.counts["dropped"] == voice_video.FLOOD_FRAMES_PER_S - 1
        await channel.handle({"type": "video.frame", "data": frame_b64()})
        assert video_events(call)[-1]["state"] == "error"
        assert video_events(call)[-1]["message"] == voice_video.TOO_FAST
        assert channel.state == "idle"

    @pytest.mark.asyncio
    async def test_only_the_latest_frame_waits_for_the_decoder(self, monkeypatch):
        gate = asyncio.Event()
        seen = []

        async def slow_thread(function, jpeg, width, height):
            seen.append(width)
            await gate.wait()
            return ("picture", width)

        monkeypatch.setattr(voice_video.asyncio, "to_thread", slow_thread)
        monkeypatch.setattr(voice_video, "MIN_FRAME_INTERVAL_S", 0.0)
        call = Call(Peer())
        channel = VideoChannel(call)
        await channel.handle({"type": "video.start", "source": "camera"})
        for width in (100, 200, 300, 400):
            await channel.handle({"type": "video.frame", "data": frame_b64(width, 100)})
            await asyncio.sleep(0)
        gate.set()
        await settle(channel)
        assert seen == [100, 400]  # The first in flight, then only the newest.

    @pytest.mark.asyncio
    async def test_a_bad_frame_or_message_stops_video_but_never_the_call(self, decoded):
        call = Call(Peer())
        channel = VideoChannel(call)
        await channel.handle({"type": "video.start", "source": "camera"})
        await channel.handle({"type": "video.frame", "data": frame_b64(1920, 1080)})
        assert video_events(call)[-1] == {"type": "video", "state": "error", "source": "camera",
                                          "message": "A video frame is larger than 1280x720."}
        for bad in ({"type": "video.start", "source": "desktop"}, {"type": "video.frame"},
                    {"type": "video.stop", "extra": 1}, {"type": "video.bogus"}):
            await channel.handle(bad)
            assert video_events(call)[-1]["state"] == "error"

    @pytest.mark.asyncio
    async def test_unavailable_engines_never_share(self, decoded):
        call = Call(Peer())
        channel = VideoChannel(call, unavailable=voice_video.UNAVAILABLE_SUBSCRIPTION)
        await channel.announce()
        await channel.handle({"type": "video.start", "source": "camera"})
        await channel.handle({"type": "video.frame", "data": frame_b64()})
        await settle(channel)
        assert [e["state"] for e in video_events(call)] == ["unavailable", "unavailable"]
        assert video_events(call)[0]["message"] == voice_video.UNAVAILABLE_SUBSCRIPTION
        assert call.upstream.pushed == [] and not decoded

    @pytest.mark.asyncio
    async def test_a_call_holding_the_pc_control_lease_never_sends_video(self, decoded):
        call = Call(Peer())
        call.lease = object()
        channel = VideoChannel(call)
        await channel.handle({"type": "video.start", "source": "screen"})
        await channel.handle({"type": "video.frame", "data": frame_b64()})
        await settle(channel)
        assert channel.peer() is None and channel.state == "idle"
        assert call.upstream.pushed == [] and call.upstream.attached == 0 and not decoded

    @pytest.mark.asyncio
    async def test_a_peer_that_refused_video_is_unavailable(self):
        call = Call(Peer(ready=False))
        channel = VideoChannel(call)
        await channel.announce()
        assert video_events(call) == [{"type": "video", "state": "unavailable",
                                       "message": voice_video.UNAVAILABLE_NEGOTIATION}]

    @pytest.mark.asyncio
    async def test_renewal_stops_sharing_until_chosen_again(self, decoded):
        old = Peer()
        call = Call(old)
        channel = VideoChannel(call)
        await channel.announce()
        await channel.handle({"type": "video.start", "source": "camera"})
        await channel.handle({"type": "video.frame", "data": frame_b64()})
        await settle(channel)
        notes = len(call.sent)
        call.restoring = True
        await channel.suspend()
        assert [e["state"] for e in video_events(call)][-2:] == ["stopped", "unavailable"]
        assert old.detached == 1 and len(call.sent) == notes  # The replaced session gets no note.
        await channel.handle({"type": "video.frame", "data": frame_b64()})
        call.upstream, call.restoring = Peer(), False
        await channel.announce()
        await settle(channel)
        assert video_events(call)[-1]["state"] == "available"
        assert call.upstream.pushed == [] and channel.state == "idle"  # No automatic resumption.

    @pytest.mark.asyncio
    async def test_close_drops_everything_quietly(self, decoded):
        call = Call(Peer())
        channel = VideoChannel(call)
        await channel.handle({"type": "video.start", "source": "camera"})
        await channel.handle({"type": "video.frame", "data": frame_b64()})
        await settle(channel)
        count = len(call.events)
        channel.close()
        await channel.handle({"type": "video.frame", "data": frame_b64()})
        await channel.announce()
        assert len(call.events) == count and call.upstream.detached == 1


def stream(model):
    websocket = AsyncMock()
    return VoiceStream(websocket, {"id": "chat"}, {"model": model, "voice": "marin", "provider_id": "p"}, "k", 5)


class TestCallSocket:
    def test_only_gpt_live_12_engines_have_video(self):
        assert stream("gpt-live-1").video is None
        assert stream("gpt-live-1.1").video is None
        plain = stream("gpt-live-1.2")
        assert plain.video is not None and plain.video.unavailable == voice_video.UNAVAILABLE_RUNTIME

    def test_subscription_12_is_unavailable_and_11_has_no_video(self, monkeypatch):
        from app.core.voice_codex import CodexVoiceStream
        sub = CodexVoiceStream(AsyncMock(), {"id": "chat"}, {"model": "gpt-live-1.2-codex", "voice": "cove",
                                                             "provider_id": "sub"}, "", 5)
        assert sub.video.unavailable == voice_video.UNAVAILABLE_SUBSCRIPTION
        old = CodexVoiceStream(AsyncMock(), {"id": "chat"}, {"model": "gpt-live-1-codex", "voice": "cove",
                                                             "provider_id": "sub"}, "", 5)
        assert old.video is None

    @pytest.mark.asyncio
    async def test_older_engines_ignore_video_messages_without_ending_the_call(self):
        call = stream("gpt-live-1")
        await call.receive_text(json.dumps({"type": "video.start", "source": "camera"}))
        await call.receive_text(json.dumps({"type": "video.frame", "data": frame_b64()}))
        await call.receive_text(json.dumps({"type": "video.stop"}))
        call.websocket.send_json.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_frame_sized_messages_pass_only_as_video_on_a_video_call(self):
        call = stream("gpt-live-1.2")
        call.video.handle = AsyncMock()
        big = json.dumps({"type": "video.frame", "data": "A" * (MAX_FRAME_BASE64 - 8)})
        await call.receive_text(big)
        call.video.handle.assert_awaited_once()
        with pytest.raises(ValueError, match="too large"):
            await call.receive_text(json.dumps({"type": "input_text", "id": "x", "text": "A" * 260_000}))
        with pytest.raises(ValueError, match="too large"):
            await call.receive_text(json.dumps({"type": "video.frame", "data": "A" * (MAX_FRAME_BASE64 + 1024)}))
        with pytest.raises(ValueError, match="too large"):
            await stream("gpt-live-1").receive_text(big)

    @pytest.mark.asyncio
    async def test_reconnect_suspends_video_and_offers_it_again(self, monkeypatch):
        call = stream("gpt-live-1.2")
        order = []
        call.video.suspend = AsyncMock(side_effect=lambda: order.append("suspend"))
        call.video.announce = AsyncMock(side_effect=lambda: order.append("announce"))
        call.upstream = AsyncMock()
        monkeypatch.setattr(call, "live_history", AsyncMock(return_value=[]))
        monkeypatch.setattr(call, "flush", AsyncMock())
        monkeypatch.setattr(call, "restore_session", AsyncMock())
        monkeypatch.setattr(call, "wait_closed", AsyncMock(return_value=False))
        await call.reconnect("renew")
        assert order == ["suspend", "announce"]


class TestRtcContract:
    def test_session_has_no_audio_format_and_keeps_the_engine(self):
        from app.core.voice_live_rtc import rtc_session_config
        session = rtc_session_config({"model": "gpt-live-1.2", "voice": "marin"}, [])
        assert session["model"] == "gpt-live-1.2" and session["audio"] == {"output": {"voice": "marin"}}

    def test_answer_must_receive_h264_video(self):
        from app.core.voice_live_rtc import video_accepted
        audio = "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 96\r\na=rtpmap:96 opus/48000/2\r\n"
        video = "m=video 9 UDP/TLS/RTP/SAVPF 97\r\na=recvonly\r\na=rtpmap:97 H264/90000\r\n"
        assert video_accepted(audio + video)
        assert not video_accepted(audio)
        assert not video_accepted(audio + video.replace("m=video 9", "m=video 0"))
        assert not video_accepted(audio + video.replace("a=recvonly", "a=inactive"))
        assert not video_accepted(audio + video.replace("H264", "VP8"))

    @pytest.mark.asyncio
    async def test_engine_and_runtime_decide_the_transport_before_any_request(self, monkeypatch):
        from app.core import voice_dependencies, voice_endpoints, voice_live_rtc
        monkeypatch.setattr(voice_endpoints, "live_rtc_url", lambda: "https://api.example.invalid/v1/live/sessions")
        monkeypatch.setattr(voice_dependencies, "availability", lambda: (True, None))
        monkeypatch.setattr(voice_live_rtc, "h264_encoder_available", lambda: True)
        assert await voice_live_rtc.stream_class({"model": "gpt-live-1.2"}) == (
            voice_live_rtc.LiveRtcVoiceStream, {"rtc_url": "https://api.example.invalid/v1/live/sessions"})
        assert (await voice_live_rtc.stream_class({"model": "gpt-live-1.1"}))[0] is VoiceStream
        monkeypatch.setattr(voice_live_rtc, "h264_encoder_available", lambda: False)
        assert (await voice_live_rtc.stream_class({"model": "gpt-live-1.2"}))[0] is VoiceStream
        monkeypatch.setattr(voice_live_rtc, "h264_encoder_available", lambda: True)
        monkeypatch.setattr(voice_dependencies, "availability", lambda: (False, "missing"))
        assert (await voice_live_rtc.stream_class({"model": "gpt-live-1.2"}))[0] is VoiceStream
        monkeypatch.setattr(voice_dependencies, "availability", lambda: (True, None))
        monkeypatch.setattr(voice_endpoints, "live_rtc_url", lambda: None)  # A dev instance without the answerer.
        assert (await voice_live_rtc.stream_class({"model": "gpt-live-1.2"}))[0] is VoiceStream


def pcm(peak: int, ms: int = 20) -> bytes:
    """``ms`` of 24 kHz PCM16 alternating between +peak and -peak."""
    return b"".join(((peak if n % 2 else -peak) & 0xFFFF).to_bytes(2, "little") for n in range(24 * ms))


class TestDeafWatchdogOnStreamedSilence:
    """#1824's deaf-session recovery when the provider's track streams quiet between replies."""

    async def talk(self, call, monkeypatch, output: list[bytes], seconds: float = 22.0):
        from types import SimpleNamespace

        from app.core import voice_stream
        now = [1000.0]
        monkeypatch.setattr(voice_stream, "time", SimpleNamespace(monotonic=lambda: now[0], time=voice_stream.time.time))
        call.flush = AsyncMock()
        await call.caption("user", "Hello there.")  # The provider heard the caller once.
        assert call.heard_this_session
        voiced = pcm(3000)
        for step in range(int(seconds / 0.02)):
            now[0] += 0.02
            await call.send_audio(output[step % len(output)])  # Provider frame, every 20 ms.
            call.count_mic(voiced)  # The caller keeps talking; nothing is transcribed.
        return now[0]

    def rtc(self):
        from app.core.voice_live_rtc import LiveRtcVoiceStream
        return LiveRtcVoiceStream(AsyncMock(), {"id": "chat"}, {"model": "gpt-live-1.2", "voice": "marin"},
                                  "unused", 5, rtc_url="https://api.example.invalid/v1/live/sessions")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("quiet", [[pcm(0)], [pcm(0), pcm(60), pcm(99)]], ids=["zeros", "codec-noise"])
    async def test_streamed_quiet_does_not_hide_a_deaf_provider(self, monkeypatch, quiet):
        call = self.rtc()
        end = await self.talk(call, monkeypatch, quiet)
        assert call.deaf.is_set()
        assert call.unheard_voiced_s >= 20.0
        # The health log still counts every frame the browser was sent.
        assert call.out_frames == 1100 and call.last_out_at == end
        assert call.last_audible_out_at is None

    @pytest.mark.asyncio
    async def test_audible_provider_speech_still_masks_its_own_echo(self, monkeypatch):
        call = self.rtc()
        await self.talk(call, monkeypatch, [pcm(2000)] + [pcm(0)] * 40)  # A word every 820 ms.
        assert not call.deaf.is_set() and call.unheard_voiced_s == 0.0

    @pytest.mark.asyncio
    async def test_socket_streams_still_treat_any_provider_audio_as_talking(self, monkeypatch):
        call = VoiceStream(AsyncMock(), {"id": "chat"}, {"model": "gpt-live-1.2", "voice": "marin"}, "unused", 5)
        end = await self.talk(call, monkeypatch, [pcm(0)])
        assert not call.deaf.is_set() and call.unheard_voiced_s == 0.0
        assert call.last_audible_out_at == call.last_out_at == end


class FakePc:
    """Stands in for RTCPeerConnection; delivers ``session.started`` on answer."""

    def __init__(self):
        self.handlers = {}
        self.readyState = "open"
        self.connectionState = "new"
        self.localDescription = type("SDP", (), {"sdp": "v=0 synthetic-offer"})()
        self.close = AsyncMock()
        self.sent = []
        self.answer = None

    def on(self, kind):
        def register(fn):
            self.handlers[kind] = fn
            return fn
        return register

    def createDataChannel(self, name):
        assert name == "oai-events"
        return self

    async def createOffer(self):
        return self.localDescription

    async def setLocalDescription(self, offer):
        pass

    async def setRemoteDescription(self, answer):
        self.answer = answer
        self.handlers["message"](json.dumps({"type": "session.started", "session": {"expires_at": 5e9}}))

    def send(self, data):
        self.sent.append(json.loads(data))


def rtc_peer(pc):
    from app.core.voice_live_rtc import LiveRtcPeer
    peer = LiveRtcPeer("https://api.example.invalid/v1/live/sessions")
    fed = []

    def make_peer():
        peer.video = type("T", (), {"currentDirection": "sendonly"})()
        return pc, fed.append, lambda sdp: sdp
    peer.make_peer = make_peer
    return peer, fed


ANSWER = "v=0\r\nm=audio 9 X 96\r\na=rtpmap:96 opus/48000/2\r\nm=video 9 X 97\r\na=recvonly\r\na=rtpmap:97 H264/90000\r\n"


class TestRtcPeer:
    @pytest.mark.asyncio
    async def test_one_post_with_the_live_webrtc_shape_and_events_pass_unchanged(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(201, json={"session": {"id": "live_x"}, "transport": {"type": "webrtc", "sdp": ANSWER}})
        pc = FakePc()
        peer, fed = rtc_peer(pc)
        session = {"model": "gpt-live-1.2", "audio": {"output": {"voice": "marin"}}}
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await peer.open(client, "test-only-key", session)
        (request,) = seen
        assert request.method == "POST" and request.url.path == "/v1/live/sessions"
        assert request.headers["authorization"] == "Bearer test-only-key"
        assert json.loads(request.content) == {"session": session,
                                               "transport": {"type": "webrtc", "sdp": "v=0 synthetic-offer"}}
        assert pc.answer == ANSWER and peer.video_ready
        assert json.loads(await peer.recv())["type"] == "session.started"
        # Live events go out as they are: never session.start, audio on the track.
        await peer.send(json.dumps({"type": "session.start", "session": {}}))
        await peer.send(json.dumps({"type": "session.input_audio.append", "audio": base64.b64encode(b"\1\2").decode()}))
        note = {"type": "session.commentary.append", "delegation_id": "d1", "content": "x" * 900}
        await peer.send(json.dumps(note))
        assert pc.sent == [note] and fed == [b"\1\2"]
        pc.handlers["message"](json.dumps({"type": "session.delegation.created", "delegation": {"id": "d2"}}))
        assert json.loads(await peer.recv()) == {"type": "session.delegation.created", "delegation": {"id": "d2"}}
        await peer.close()
        pc.close.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [400, 401, 403, 429, 500])
    async def test_refusal_names_only_the_status_and_closes_the_peer(self, status):
        pc = FakePc()
        peer, _ = rtc_peer(pc)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(
                status, json={"error": {"message": "synthetic-private-value"}}))) as client:
            with pytest.raises(ValueError) as error:
                await peer.open(client, "test-only-key", {})
        assert "synthetic-private-value" not in str(error.value) and str(status) in str(error.value)
        pc.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_an_answer_without_video_leaves_video_unavailable(self):
        pc = FakePc()
        peer, _ = rtc_peer(pc)
        audio_only = ANSWER.split("m=video")[0]
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(
                201, json={"transport": {"type": "webrtc", "sdp": audio_only}}))) as client:
            await peer.open(client, "test-only-key", {})
        assert not peer.video_ready
        with pytest.raises(ValueError):
            peer.push_video(object())
        await peer.close()

    @pytest.mark.asyncio
    async def test_stream_start_failures_are_sanitized_and_refusals_never_retry(self, monkeypatch):
        from app.core import http_client
        from app.core.voice_live_rtc import LiveRtcRefused, LiveRtcVoiceStream
        from app.core.voice_stream import VoiceReconnectRefused
        monkeypatch.setattr(http_client, "get_http_client", lambda: "client")
        call = LiveRtcVoiceStream(AsyncMock(), {"id": "chat"}, {"model": "gpt-live-1.2", "voice": "marin",
                                                                "provider_id": "p"}, "k", 5, rtc_url="u")
        call.upstream = AsyncMock()
        call.upstream.open.side_effect = RuntimeError("synthetic-private-value")
        with pytest.raises(ValueError) as error:
            await call.start_live([])
        assert "synthetic-private-value" not in str(error.value)
        call.upstream.open.side_effect = LiveRtcRefused(401)
        with pytest.raises(VoiceReconnectRefused):
            await call.start_live([])
        assert call.upstream.open.await_count == 2  # One request per start; no fallback socket.

    @pytest.mark.asyncio
    async def test_stream_waits_for_started_and_greets_once(self, monkeypatch):
        from app.core import http_client
        from app.core.voice_live_rtc import LiveRtcVoiceStream
        monkeypatch.setattr(http_client, "get_http_client", lambda: "client")
        call = LiveRtcVoiceStream(AsyncMock(), {"id": "chat"}, {"model": "gpt-live-1.2", "voice": "marin",
                                                                "provider_id": "p"}, "k", 5, rtc_url="u")
        monkeypatch.setattr(call, "greeting", AsyncMock(return_value="Say hi."))
        call.upstream = AsyncMock()
        call.upstream.recv.side_effect = [json.dumps({"type": "session.started", "session": {"expires_at": 5e9}})]
        await call.start_live([])
        session = call.upstream.open.call_args.args[2]
        assert "format" not in session["audio"] and session["model"] == "gpt-live-1.2"
        assert call.expires_at == 5e9
        sent = [json.loads(c.args[0]) for c in call.upstream.send.call_args_list]
        assert [e["type"] for e in sent] == ["session.instructions.append"]
        assert sent[0]["event_id"] == call.opening_event_id

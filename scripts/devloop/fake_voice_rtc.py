"""The fake voice provider's GPT Live WebRTC answerer: ``POST /v1/live/sessions``.

GPT-Live-1.2 calls on a dev instance run :class:`app.core.voice_live_rtc.LiveRtcPeer`
against this, on its own loopback port (``FakeVoice.rtc_url``, which the dev
loop names in ``SHUFFLE_DEV_FAKE_VOICE_RTC_URL``). It is a real aiortc peer, as
the Live API is to the app:

* The POST body is checked for the Live WebRTC shape (``session`` plus
  ``transport: {"type": "webrtc", "sdp": ...}``) and answered with 201 and
  ``transport.sdp``; ``session.started`` follows on the ``oai-events`` channel.
* The channel carries the same JSON events as the Live socket, played by the
  ordinary :class:`scripts.devloop.fake_voice.Session` with its scenarios.
* Caller audio arrives on the audio track and counts as microphone audio;
  the fake's speech goes back on its own audio track.
* Video arrives on the H.264 track. Only counts, sizes and an 8x8 average-hash
  fingerprint of each changed picture are kept (``video.frame`` log entries
  and ``GET /fake/video``), enough to prove frames and sources change without
  holding any picture.

Nothing here runs without aiortc (:func:`serve` returns None).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
from fractions import Fraction
from typing import Any
from urllib.parse import urlsplit

LIVE_PATH = "/v1/live/sessions"
MAX_BODY_BYTES = 256_000
MAX_HEAD_BYTES = 16_384
SAMPLE_RATE = 24000
# The fake's speech queued on its audio track: at most this many seconds.
MAX_SPEECH_S = 20


def fingerprint(frame) -> str:
    """A 64-bit average hash of the picture: changes with the picture, reveals nothing."""
    small = frame.reformat(width=8, height=8, format="gray")
    plane = small.planes[0]
    data = bytes(plane)
    pixels = [data[row * plane.line_size + col] for row in range(8) for col in range(8)]
    mean = sum(pixels) / 64
    return f"{sum(1 << i for i, value in enumerate(pixels) if value > mean):016x}"


class RtcSide:
    """One WebRTC session's transport, shaped like the socket a Session uses."""

    def __init__(self, server: RtcServer, pc) -> None:
        self.server, self.pc = server, pc
        self.channel = None
        self.close_code = None
        self.transport = self  # Session's "drop" calls ws.transport.abort().
        self.speech = bytearray()
        self.config: dict = {}
        self.extra: dict = {}
        self.session: Any = None
        self.video: dict = {"frames": 0, "width": None, "height": None, "fingerprint": None,
                            "fingerprints": 0, "tracks": 0}
        self.tasks: set[asyncio.Task] = set()
        self.ending: asyncio.Future | None = None

    # ── what Session calls ──
    async def send(self, text: str) -> None:
        if self.channel is not None and self.channel.readyState == "open":
            self.channel.send(text)

    async def close(self) -> None:
        await asyncio.sleep(0.2)  # Let a just-sent session.closed leave first.
        await self.end()

    def abort(self) -> None:
        """A dropped connection: the peer goes away without ``session.closed``."""
        self.spawn(self.end())

    def speak(self, pcm: bytes) -> None:
        if len(self.speech) < SAMPLE_RATE * 2 * MAX_SPEECH_S:
            self.speech.extend(pcm)

    # ── lifecycle ──
    def spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def end(self) -> None:
        """Close once; every caller waits for that one close to finish."""
        if self.ending is None:
            self.ending = asyncio.ensure_future(self._end())
        await asyncio.shield(self.ending)

    async def _end(self) -> None:
        await self.pc.close()
        if self.session is not None:
            await self.session.finish()

    async def channel_opened(self) -> None:
        await self.session.start_live(self.config, **self.extra)

    async def watch_audio(self, track) -> None:
        from aiortc.mediastreams import MediaStreamError
        from av import AudioResampler
        resampler = AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
        with contextlib.suppress(MediaStreamError, asyncio.CancelledError):
            while True:
                for frame in resampler.resample(await track.recv()):
                    self.session.count_pcm(bytes(frame.planes[0])[:frame.samples * 2])

    async def watch_video(self, track) -> None:
        from aiortc.mediastreams import MediaStreamError
        self.video["tracks"] += 1
        self.session.log("video.track", state="receiving")
        with contextlib.suppress(MediaStreamError, asyncio.CancelledError):
            while True:
                frame = await track.recv()
                self.video["frames"] += 1
                size = (frame.width, frame.height)
                mark = fingerprint(frame)
                if size != (self.video["width"], self.video["height"]) or mark != self.video["fingerprint"]:
                    self.video.update(width=size[0], height=size[1], fingerprint=mark)
                    self.video["fingerprints"] += 1
                    self.session.log("video.frame", frames=self.video["frames"], width=size[0],
                                     height=size[1], fingerprint=mark)
        self.session.log("video.track", state="ended", frames=self.video["frames"])

    def stats(self) -> dict:
        return {"session": self.session.number if self.session else None, **self.video}


def speaker_track(side: RtcSide):
    from aiortc import AudioStreamTrack
    from av import AudioFrame

    class Speaker(AudioStreamTrack):
        samples = 0

        async def recv(self):
            await super().recv()  # 20 ms pacing.
            frame = AudioFrame(format="s16", layout="mono", samples=480)
            frame.sample_rate, frame.time_base = SAMPLE_RATE, Fraction(1, SAMPLE_RATE)
            frame.pts = self.samples
            self.samples += 480
            chunk = bytes(side.speech[:960])
            del side.speech[:960]
            frame.planes[0].update(chunk.ljust(960, b"\0"))
            return frame

    return Speaker()


class RtcServer:
    """The answerer's loopback HTTP endpoint and its peer connections."""

    def __init__(self, fake) -> None:
        self.fake = fake
        self.sides: list[RtcSide] = []
        self.server: asyncio.base_events.Server | None = None
        self.port = 0

    async def start(self) -> None:
        self.server = await asyncio.start_server(self.http, "127.0.0.1", 0, limit=MAX_HEAD_BYTES)
        self.port = self.server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        if self.server is not None:
            self.server.close()
        for side in list(self.sides):
            with contextlib.suppress(Exception):
                await side.end()
            for task in list(side.tasks):
                task.cancel()
            await asyncio.gather(*side.tasks, return_exceptions=True)

    def video_stats(self) -> list[dict]:
        return [side.stats() for side in self.sides if side.video["tracks"]]

    async def http(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        status, body = 400, {"error": {"message": "Bad request."}}
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers = {name.strip().lower(): value.strip()
                       for name, value in (line.split(":", 1) for line in lines[1:] if ":" in line)}
            length = int(headers.get("content-length") or 0)
            if method != "POST" or urlsplit(target).path != LIVE_PATH:
                status, body = 404, {"error": {"message": "Not found."}}
            elif not 0 < length <= MAX_BODY_BYTES:
                status, body = 413, {"error": {"message": "Body too large."}}
            else:
                payload = json.loads(await asyncio.wait_for(reader.readexactly(length), 10))
                status, body = await self.answer(payload, headers.get("authorization", "").startswith("Bearer "))
        except (ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
            pass
        data = json.dumps(body).encode()
        reason = {201: "Created", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found",
                  413: "Payload Too Large"}.get(status, "OK")
        writer.write(f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\n"
                     f"Content-Length: {len(data)}\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n"
                     .encode() + data)
        with contextlib.suppress(ConnectionError):
            await writer.drain()
        writer.close()

    async def answer(self, payload: Any, bearer: bool) -> tuple[int, dict]:
        from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

        from scripts.devloop.fake_voice import Session

        transport = payload.get("transport") if isinstance(payload, dict) else None
        config = payload.get("session") if isinstance(payload, dict) else None
        if (not isinstance(transport, dict) or set(transport) != {"type", "sdp"} or transport["type"] != "webrtc"
                or not isinstance(transport["sdp"], str) or not isinstance(config, dict)
                or set(payload) != {"session", "transport"}):
            self.fake.log("rtc.bad_request")
            return 400, {"error": {"message": "Expected session and a WebRTC transport."}}
        if not bearer:
            return 401, {"error": {"message": "Missing API key."}}
        offer = transport["sdp"]
        pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        side = RtcSide(self, pc)
        session = Session(self.fake, side, "live", next(self.fake._numbers))
        session.rtc, side.session, side.config = side, session, config
        video_offered = "m=video" in offer and "H264/" in offer.upper()
        side.extra = {"transport": "webrtc", "audio_format": "format" in (config.get("audio") or {}),
                      "video_offered": video_offered}
        self.sides.append(side)
        session.log("session.open", path=LIVE_PATH, transport="webrtc", bearer=bearer)

        @pc.on("datachannel")
        def channel(ch):
            if ch.label != "oai-events":
                session.log("rtc.unexpected_channel")
                return
            side.channel = ch

            @ch.on("message")
            def message(raw):
                try:
                    event = json.loads(raw)
                except (TypeError, ValueError):
                    session.log("bad_json")
                    return
                if isinstance(event, dict):
                    side.spawn(session.handle(event))

            @ch.on("close")
            def closed():
                side.spawn(side.end())

            side.spawn(side.channel_opened())

        @pc.on("track")
        def track(t):
            side.spawn(side.watch_audio(t) if t.kind == "audio" else side.watch_video(t))

        @pc.on("connectionstatechange")
        async def state():
            if pc.connectionState in ("failed", "closed"):
                await side.end()

        await pc.setRemoteDescription(RTCSessionDescription(sdp=offer, type="offer"))
        pc.addTrack(speaker_track(side))
        await pc.setLocalDescription(await pc.createAnswer())
        return 201, {"session": {"id": f"fake_live_{session.number}"},
                     "transport": {"type": "webrtc", "sdp": pc.localDescription.sdp}}


async def serve(fake) -> RtcServer | None:
    try:
        import aiortc  # noqa: F401
        import av  # noqa: F401
    except (ImportError, OSError):
        fake.log("rtc.unavailable")
        return None
    server = RtcServer(fake)
    await server.start()
    return server

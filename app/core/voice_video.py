"""Live video input on a voice call: the browser's camera or screen, seen by GPT-Live-1.2.

Signalling rides the call's existing authenticated audio socket next to the
binary PCM frames (no new route). The browser sends JSON only:

* ``{"type": "video.start", "source": "camera"|"screen"}`` after the user chose
  to share and granted permission,
* ``{"type": "video.frame", "data": <base64 JPEG>}`` at most :data:`TARGET_FPS`
  a second, at most 1280x720 (or 720x1280), at most :data:`MAX_JPEG_BYTES`,
* ``{"type": "video.stop"}``, which stops only the video.

The server answers with ``{"type": "video", "state": ..., "source"?, "mode"?,
"message"?}``: ``available`` (this call can now try video; not proof that the
model sees anything), ``unavailable`` (this engine or session cannot take
video), ``sharing`` (sent once the first frame was accepted and handed to the
negotiated upstream), ``stopped`` and ``error`` (sharing ended; the voice call
carries on). Engines older than GPT-Live-1.2 send no video events at all.

``mode`` is always ``"native"``: frames go only to the GPT-Live-1.2 API session
as its own WebRTC video track. There is no assisted path: no frame is ever
sent to another model, stored, logged or handed to the chat agent.

Every bound is checked before any decoding: message size, frame rate, base64
length, JPEG size and the dimensions read from the JPEG header. Only the latest
frame waits for the decoder; older ones are dropped. Decoding runs off the
event loop, so audio never waits for video. A provider reconnect or renewal
stops sharing; it restarts only when the user chooses to share again.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import time
import uuid
from collections import deque
from fractions import Fraction

from fastapi import WebSocketDisconnect

from app.core.voice_progress import EPHEMERAL
from app.core.voice_prompts import VIDEO_SHARING_NOTE, VIDEO_STOPPED_NOTE

logger = logging.getLogger(__name__)

SOURCES = ("camera", "screen")
MODE = "native"
TARGET_FPS = 6
# A frame arriving sooner than this after the last accepted one is dropped
# (some slack for timer jitter in the browser).
MIN_FRAME_INTERVAL_S = 0.8 / TARGET_FPS
# More frame messages than this within one second is a misbehaving client:
# sharing stops with an error, the call carries on.
FLOOD_FRAMES_PER_S = 5 * TARGET_FPS
MAX_LONG_SIDE = 1280
MAX_SHORT_SIDE = 720
MIN_SIDE = 16
MAX_JPEG_BYTES = 200 * 1024
MAX_FRAME_BASE64 = 4 * -(-MAX_JPEG_BYTES // 3)
# One ``video.frame`` message: the base64 text plus its small JSON wrapper.
MAX_FRAME_MESSAGE_BYTES = MAX_FRAME_BASE64 + 256
# Without a new frame the last one is sent again this often, so the provider
# can recover a lost keyframe while a still screen is shared.
KEEPALIVE_S = 1.0
# Baseline, extended and progressive Huffman JPEG only.
_SOF_MARKERS = frozenset({0xC0, 0xC1, 0xC2})
_UNSUPPORTED_SOF = frozenset({0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF})

UNAVAILABLE_SUBSCRIPTION = ("Video isn't available on the ChatGPT subscription voice. "
                            "Voice works as usual; use GPT-Live-1.2 on an OpenAI API key for video.")
UNAVAILABLE_RUNTIME = ("Video needs the optional WebRTC voice components on this worker. "
                       "Voice works as usual.")
UNAVAILABLE_NEGOTIATION = "The voice provider did not accept video for this call. Voice works as usual."
UNAVAILABLE_RENEWING = "Video stopped while the voice connection reconnects. Share again once it is back."
NOT_READY = "Video isn't available on this call right now."
INVALID_MESSAGE = "The video message was not understood."
TOO_FAST = "Video frames arrived faster than allowed."
UNREADABLE = "A video frame could not be read."
SEND_FAILED = "Video could not be sent to the voice provider."


class VideoFrameRejected(ValueError):
    """A frame outside the bounds; the message is safe to show the caller."""


def fits(width: int, height: int) -> bool:
    """Landscape up to 1280x720 or portrait up to 720x1280."""
    if min(width, height) < MIN_SIDE:
        return False
    return max(width, height) <= MAX_LONG_SIDE and min(width, height) <= MAX_SHORT_SIDE


def jpeg_dimensions(data: bytes) -> tuple[int, int]:
    """``(width, height)`` from the JPEG frame header, without decoding anything."""
    size = len(data)
    if size < 4 or data[0] != 0xFF or data[1] != 0xD8:
        raise VideoFrameRejected("A video frame is not a JPEG image.")
    at = 2
    while at + 4 <= size:
        if data[at] != 0xFF:
            break
        marker = data[at + 1]
        if marker == 0xFF:  # Fill byte.
            at += 1
            continue
        if marker == 0x01 or 0xD0 <= marker <= 0xD8:  # Markers without a length.
            at += 2
            continue
        if marker in (0xD9, 0xDA):  # End of image or scan data before a frame header.
            break
        length = int.from_bytes(data[at + 2:at + 4], "big")
        if length < 2 or at + 2 + length > size:
            break
        if marker in _UNSUPPORTED_SOF:
            raise VideoFrameRejected("This JPEG encoding is not supported for video.")
        if marker in _SOF_MARKERS:
            if length < 8:
                break
            height = int.from_bytes(data[at + 5:at + 7], "big")
            width = int.from_bytes(data[at + 7:at + 9], "big")
            if data[at + 9] not in (1, 3):
                raise VideoFrameRejected("This JPEG encoding is not supported for video.")
            return width, height
        at += 2 + length
    raise VideoFrameRejected("A video frame is not a complete JPEG image.")


def parse_frame(data) -> tuple[bytes, int, int]:
    """Check one ``video.frame`` payload; ``(jpeg, width, height)``. Never decodes pixels."""
    if not isinstance(data, str) or not data:
        raise VideoFrameRejected(INVALID_MESSAGE)
    if len(data) > MAX_FRAME_BASE64:
        raise VideoFrameRejected("A video frame is larger than 200 KiB.")
    try:
        jpeg = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise VideoFrameRejected(INVALID_MESSAGE) from None
    if len(jpeg) > MAX_JPEG_BYTES:
        raise VideoFrameRejected("A video frame is larger than 200 KiB.")
    width, height = jpeg_dimensions(jpeg)
    if not fits(width, height):
        raise VideoFrameRejected("A video frame is larger than 1280x720.")
    return jpeg, width, height


def decode_jpeg(jpeg: bytes, width: int, height: int):
    """The frame as an encoder-ready ``av.VideoFrame``. Blocking: run it in a thread."""
    import av
    try:
        codec = av.CodecContext.create("mjpeg", "r")
        frames = codec.decode(av.Packet(jpeg)) or codec.decode(None)
    except (av.FFmpegError, ValueError):
        raise VideoFrameRejected(UNREADABLE) from None
    if len(frames) != 1:
        raise VideoFrameRejected(UNREADABLE)
    frame = frames[0]
    if (frame.width, frame.height) != (width, height):
        raise VideoFrameRejected(UNREADABLE)
    # H.264 4:2:0 needs even sides.
    return frame.reformat(width=width - width % 2, height=height - height % 2, format="yuv420p")


_feed_class = None


def video_feed():
    """The outgoing video track of one provider session, paced to :data:`TARGET_FPS`.

    One per session, kept for its life: the RTP sender may be waiting in
    ``recv`` when sharing stops, and a stopped track would end its send loop
    for good. Paused, it hands out nothing (not even the last frame) until the
    next share puts a frame of its own.
    """
    global _feed_class
    if _feed_class is None:
        from aiortc.mediastreams import MediaStreamError, MediaStreamTrack

        class VideoFeed(MediaStreamTrack):
            kind = "video"

            def __init__(self):
                super().__init__()
                self.frame = None
                self.fresh = asyncio.Event()
                self.started = None
                self.next_at = 0.0
                self.sent = 0

            def put(self, frame) -> None:
                self.frame = frame
                self.fresh.set()

            def pause(self) -> None:
                self.frame = None
                self.fresh.clear()

            async def recv(self):
                while True:
                    if self.readyState != "live":
                        raise MediaStreamError
                    wait = self.next_at - time.monotonic()
                    if wait > 0:
                        await asyncio.sleep(wait)
                    if self.frame is None:
                        await self.fresh.wait()  # Paused: wait for the next share.
                    elif not self.fresh.is_set():
                        try:
                            await asyncio.wait_for(self.fresh.wait(), KEEPALIVE_S)
                        except TimeoutError:
                            pass  # Send the still picture again.
                    self.fresh.clear()
                    frame = self.frame
                    if frame is not None and self.readyState == "live":
                        break
                now = time.monotonic()
                if self.started is None:
                    self.started = now
                self.next_at = now + 1 / TARGET_FPS
                frame.pts = int((now - self.started) * 90_000)
                frame.time_base = Fraction(1, 90_000)
                self.sent += 1
                return frame

            def stop(self) -> None:
                self.frame = None
                self.fresh.set()
                super().stop()

        _feed_class = VideoFeed
    return _feed_class()


class VideoChannel:
    """One call's video state. ``unavailable`` names why this engine never takes video.

    The upstream it feeds is the call's current provider peer, read when used:
    one that negotiated video exposes ``video_ready``, ``push_video(frame)``,
    ``attach_video()`` and ``detach_video()``.
    """

    def __init__(self, call, *, unavailable: str | None = None):
        self.call = call
        self.unavailable = unavailable
        self.state = "idle"  # idle | starting | sharing
        self.source: str | None = None
        self.generation = 0
        self.offered = False
        self.pending: tuple[int, bytes, int, int] | None = None
        self.decoder: asyncio.Task | None = None
        self.attached = None  # The peer whose video track carries this share.
        self.lock = asyncio.Lock()
        self.last_accepted = float("-inf")
        self.arrivals: deque[float] = deque()
        self.counts = {"accepted": 0, "dropped": 0, "late": 0}
        self.closed = False

    # ── what the call can do now ──
    def peer(self):
        peer = self.call.upstream
        # Never on a call holding the PC-control lease (those calls carry no video).
        if (self.unavailable is None and not self.closed and not self.call.closed and not self.call.restoring
                and getattr(self.call, "lease", None) is None and getattr(peer, "video_ready", False)):
            return peer
        return None

    def reason(self) -> str:
        return self.unavailable or UNAVAILABLE_NEGOTIATION

    async def emit(self, state: str, **fields) -> None:
        try:
            await self.call.emit({"type": "video", "state": state, **fields})
        except (RuntimeError, WebSocketDisconnect, OSError):
            pass  # The browser leg ends the call on its own.

    async def announce(self) -> None:
        """After ready, and after each restored provider session."""
        if self.closed:
            return
        if self.peer() is not None:
            self.offered = True
            await self.emit("available", mode=MODE)
        else:
            self.offered = False
            await self.emit("unavailable", message=self.reason())

    async def suspend(self) -> None:
        """The provider session is being replaced: sharing ends until chosen again."""
        await self.stop("renew")
        if self.offered:
            self.offered = False
            await self.emit("unavailable", message=UNAVAILABLE_RENEWING)

    # ── browser messages ──
    async def handle(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "video.frame" and set(event) == {"type", "data"}:
            await self.frame(event["data"])
        elif kind == "video.start" and set(event) == {"type", "source"} and event["source"] in SOURCES:
            await self.start(event["source"])
        elif kind == "video.stop" and set(event) == {"type"}:
            await self.stop("user")
        else:
            await self.stop("error", INVALID_MESSAGE)

    async def start(self, source: str) -> None:
        async with self.lock:
            if self.peer() is None:
                await self.emit("unavailable", message=self.reason() if self.unavailable or not self.call.restoring
                                else UNAVAILABLE_RENEWING)
                return
            if self.state != "idle":
                await self._stop_locked("switch")
            self.generation += 1
            self.state, self.source = "starting", source
            self.last_accepted = float("-inf")
            self.arrivals.clear()
            self.counts = {"accepted": 0, "dropped": 0, "late": 0}

    async def frame(self, data) -> None:
        if self.state == "idle":
            self.counts["late"] += 1  # After a stop, before a start: never sent.
            return
        now = time.monotonic()
        self.arrivals.append(now)
        while now - self.arrivals[0] > 1.0:
            self.arrivals.popleft()
        if len(self.arrivals) > FLOOD_FRAMES_PER_S:
            await self.stop("error", TOO_FAST)
            return
        if now - self.last_accepted < MIN_FRAME_INTERVAL_S:
            self.counts["dropped"] += 1
            return
        try:
            jpeg, width, height = parse_frame(data)
        except VideoFrameRejected as exc:
            await self.stop("error", str(exc))
            return
        self.last_accepted = now
        if self.pending is not None:
            self.counts["dropped"] += 1  # Latest frame only.
        self.pending = (self.generation, jpeg, width, height)
        if self.decoder is None or self.decoder.done():
            self.decoder = asyncio.create_task(self._decode())

    async def _decode(self) -> None:
        while self.pending is not None and not self.closed:
            generation, jpeg, width, height = self.pending
            self.pending = None
            try:
                frame = await asyncio.to_thread(decode_jpeg, jpeg, width, height)
            except VideoFrameRejected as exc:
                if generation == self.generation:
                    await self.stop("error", str(exc))
                continue
            async with self.lock:
                if generation != self.generation or self.state == "idle":
                    continue  # Stopped, switched or renewed meanwhile: never sent.
                peer = self.peer()
                if peer is None:
                    if self.call.restoring:
                        continue
                    await self._stop_locked("error", SEND_FAILED)
                    continue
                try:
                    peer.push_video(frame)
                    if self.attached is not peer:
                        peer.attach_video()
                        self.attached = peer
                except Exception:  # noqa: BLE001 - never end the voice call for video
                    logger.warning("Voice %s: attaching the video track failed", self.call.session_id)
                    await self._stop_locked("error", SEND_FAILED)
                    continue
                self.counts["accepted"] += 1
                if self.state == "starting":
                    self.state = "sharing"
                    logger.info("Voice %s: %s video sharing started", self.call.session_id, self.source)
                    await self.note(VIDEO_SHARING_NOTE)
                    await self.emit("sharing", source=self.source, mode=MODE)

    async def stop(self, reason: str, message: str | None = None) -> None:
        async with self.lock:
            await self._stop_locked(reason, message)

    async def _stop_locked(self, reason: str, message: str | None = None) -> None:
        was, source = self.state, self.source
        self.generation += 1
        self.pending = None
        self.state, self.source = "idle", None
        self._detach()
        if was != "idle":
            logger.info("Voice %s: %s video stopped (%s; %d frames sent, %d dropped, %d after stop)",
                        self.call.session_id, source, reason, self.counts["accepted"],
                        self.counts["dropped"], self.counts["late"])
        if was == "sharing" and reason != "renew":
            # A replaced session is gone; the live one is told the view ended.
            await self.note(VIDEO_STOPPED_NOTE, source)
        if reason == "error":
            await self.emit("error", message=message or SEND_FAILED, **({"source": source} if source else {}))
        elif reason in ("user", "switch") or was != "idle":
            await self.emit("stopped", **({"source": source} if source else {}))

    def _detach(self) -> None:
        peer, self.attached = self.attached, None
        if peer is not None:
            try:
                peer.detach_video()
            except Exception:
                logger.debug("Voice %s: detaching video failed", self.call.session_id, exc_info=True)

    async def note(self, template: str, source: str | None = None) -> None:
        """A silent session update; dropped (never replayed later) if it cannot go now."""
        what = "screen" if (source or self.source) == "screen" else "camera"
        try:
            await self.call.send({"type": "session.instructions.append", "event_id": str(uuid.uuid4()),
                                  "delegation_id": None, "content": template.format(what=what), EPHEMERAL: True})
        except Exception:  # noqa: BLE001 - a video note never ends the call
            logger.warning("Voice %s: could not send the video state note", self.call.session_id)

    def close(self) -> None:
        """The call ended: drop everything, send nothing more."""
        self.closed = True
        self.generation += 1
        self.pending = None
        self.state = "idle"
        if self.decoder is not None:
            self.decoder.cancel()
        self._detach()

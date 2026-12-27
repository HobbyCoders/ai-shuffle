"""Decode one bounded Read of a media file from an already authorized file handle."""

from __future__ import annotations

import base64
import sys
import time
from array import array
from fractions import Fraction
from threading import BoundedSemaphore
from typing import Any, BinaryIO

from fluid.audio import MAX_RECORDING_SECONDS, PCM_RATE, PCM_TYPE, RECORDING_BITRATE, RECORDING_TYPE
from fluid.tools.builtins.read import MEDIA_FORMATS
from fluid.tools.registry import ToolImage, ToolOutcome

_RATE = PCM_RATE
_MAX_SECONDS = 12  # Video, which also carries frames. An audio file plays whole.
_MAX_PIXELS = 4096 * 2160
_MAX_BYTES = 128 * 1024 * 1024
# 19 minutes of 96 kHz stereo 32-bit WAV is 0.8 GiB. Read in small pieces.
_MAX_RECORDING_BYTES = 1024 * 1024 * 1024
_RECORDING_DEADLINE = 60
_DECODERS = BoundedSemaphore(2)


class _ClipError(Exception):
    """Safe diagnostic, never a libav message containing file data."""


class _Input:
    """Expose only the pinned stream, without a filename or unbounded reads."""

    def __init__(self, stream: BinaryIO):
        self.read_bytes = stream.read
        self.seek = stream.seek
        self.tell = stream.tell
        self.remaining = _MAX_BYTES
        self.deadline = time.monotonic() + 15

    def read(self, size: int) -> bytes:
        if not 0 <= size <= self.remaining or time.monotonic() > self.deadline:
            raise _ClipError("Media read budget exceeded. Try a smaller file.")
        data = self.read_bytes(size)
        self.remaining -= len(data)
        return data


def _deny_open(*args: Any) -> None:
    raise _ClipError("Read cannot open external media resources.")


def _jpeg(av: Any, frame: Any) -> ToolImage:
    # Use PyAV directly: Pillow and numpy are not required by the voice extra.
    scale = min(1, 768 / max(frame.width, frame.height))
    codec = av.CodecContext.create("mjpeg", "w")
    codec.width = max(2, int(frame.width * scale / 2) * 2)
    codec.height = max(2, int(frame.height * scale / 2) * 2)
    codec.pix_fmt = "yuvj420p"
    codec.time_base = Fraction(1, 1)
    codec.thread_count = 1
    image = frame.reformat(width=codec.width, height=codec.height, format=codec.pix_fmt)
    packets = codec.encode(image) + codec.encode(None)
    data = b"".join(bytes(packet) for packet in packets)
    if not data:
        raise _ClipError("Cannot encode the video frame.")
    return ToolImage(
        media_type="image/jpeg", data=base64.b64encode(data).decode("ascii")
    )


def _mp3(av: Any, pcm: bytes, deadline: float) -> bytes:
    """Constant bitrate, so fluid can tell a recording's length from its size."""
    codec = av.CodecContext.create("libmp3lame", "w")
    codec.sample_rate = _RATE
    codec.layout = "mono"
    codec.format = "s16p"
    codec.bit_rate = RECORDING_BITRATE
    codec.time_base = Fraction(1, _RATE)
    codec.open()
    size = (codec.frame_size or 1152) * 2
    out = bytearray()
    for pos in range(0, len(pcm), size):
        if time.monotonic() > deadline:
            raise _ClipError("Media decode budget exceeded. Try a shorter duration_seconds.")
        part = pcm[pos : pos + size]
        frame = av.AudioFrame(format="s16p", layout="mono", samples=len(part) // 2)
        plane = frame.planes[0]
        plane.update(part.ljust(plane.buffer_size, b"\0"))
        frame.sample_rate = _RATE
        frame.time_base = codec.time_base
        frame.pts = pos // 2
        for packet in codec.encode(frame):
            out += bytes(packet)
    for packet in codec.encode(None):
        out += bytes(packet)
    return bytes(out)


def _decode(
    av: Any,
    source: _Input,
    container: Any,
    start: float,
    length: float | None,
    include_audio: bool,
) -> tuple[str, tuple[ToolImage, ...], bytes, bool]:
    """Return the notes, frames, PCM and whether this is an audio file."""
    origin = (container.start_time or 0) / av.time_base
    duration = (container.duration or 0) / av.time_base
    video = next(
        (
            s
            for s in container.streams.video
            if not s.disposition & av.stream.Disposition.attached_pic
        ),
        None,
    )
    audio = next(iter(container.streams.audio), None)
    if video is None and audio is not None and not include_audio:
        raise _ClipError("This model cannot receive audio. Use an audio-capable model.")
    recording = video is None and audio is not None
    if recording:
        # The container's duration can be an estimate (an MP3 without a header),
        # so it must not cut the end off: play until the samples stop.
        end = start + (length or MAX_RECORDING_SECONDS)
        source.remaining = _MAX_RECORDING_BYTES
        source.deadline = time.monotonic() + _RECORDING_DEADLINE
    else:
        if (length or 0) > _MAX_SECONDS:
            raise _ClipError(f"Video plays at most {_MAX_SECONDS} duration_seconds at a time.")
        end = start + (length or _MAX_SECONDS)
        if duration > 0:
            end = min(end, duration)
        if end <= start:
            raise _ClipError(f"Start is past the media duration ({duration:.3f}s).")
    tracks = [s for s in (video, audio if include_audio else None) if s is not None]
    if not tracks:
        raise _ClipError("No playable audio or video track.")
    if video and video.width * video.height > _MAX_PIXELS:
        raise _ClipError("Video exceeds the frame size limit (4096 × 2160 pixels).")
    for track in tracks:
        track.thread_count = 1
    if start > 0.5:
        # Seek backwards for keyframes and audio filter preroll. Discard preroll below.
        container.seek(int((origin + start - 0.5) * av.time_base))

    # Place output samples by presentation time, not packet boundaries. Preserve
    # gaps as silence, trim any codec padding and never include a plane's stride.
    samples = round((end - start) * _RATE)
    pcm = bytearray(samples * 2)
    first, last = samples, 0
    resampler = av.AudioResampler(format="s16", layout="mono", rate=_RATE)

    overrun = False

    def collect(frame: Any) -> None:
        nonlocal first, last, overrun
        if frame is not None and (
            frame.sample_rate <= 0 or frame.samples > frame.sample_rate * 4
        ):
            raise _ClipError("Unsupported audio frame size.")
        for chunk in resampler.resample(frame):
            if chunk.time is None:
                raise _ClipError("Cannot locate this clip: missing audio timestamps.")
            pos = round((chunk.time - origin - start) * _RATE)
            lo, hi = max(0, pos), min(samples, pos + chunk.samples)
            # The last frame can cross the end with no later frame to show that
            # the file goes on. One sample over is only rounding.
            overrun = overrun or pos + chunk.samples > samples + 1
            if hi > lo:
                view = memoryview(chunk.planes[0])
                pcm[2 * lo : 2 * hi] = view[2 * (lo - pos) : 2 * (hi - pos)]
                first, last = min(first, lo), max(last, hi)

    frames = []
    latest = None
    finished = set()
    pixels = 0
    for count, packet in enumerate(container.demux(*tracks)):
        # A recording has many small packets; its deadline bounds the work.
        if (count >= 8192 and not recording) or time.monotonic() > source.deadline:
            raise _ClipError("Media decode budget exceeded. Try a shorter duration_seconds.")
        if packet.stream.index in finished:
            continue
        for frame in packet.decode():
            if frame.time is None:
                raise _ClipError("Cannot locate this clip: missing media timestamps.")
            timestamp = frame.time - origin
            if timestamp >= end:
                finished.add(packet.stream.index)
                break
            if packet.stream == video:
                pixels += frame.width * frame.height
                if frame.width * frame.height > _MAX_PIXELS or pixels > 4_000_000_000:
                    raise _ClipError(
                        "Media decode budget exceeded. Try a smaller video."
                    )
                if timestamp >= start:
                    latest = (timestamp, frame)
                    if (
                        len(frames) < 4
                        and timestamp >= start + len(frames) * (end - start) / 4
                    ):
                        frames.append(latest)
            else:
                collect(frame)
        if len(finished) == len(tracks):
            break
    if audio and include_audio:
        collect(None)
    if latest and len(frames) < 4 and latest[0] > frames[-1][0]:
        frames.append(latest)
    if not frames and last <= first:
        raise _ClipError(
            "No media samples in this interval. Try an earlier start_seconds."
        )

    more = bool(finished) if duration <= 0 else end < duration
    if recording:
        more = bool(finished) or overrun
        if not more:
            duration = end = start + last / _RATE
        elif duration <= end:
            duration = 0  # The estimate is wrong: there is sound after it.
    total = f"{duration:.3f}s" if duration > 0 else "unknown"
    notes = [f"Duration: {total}. Clip window: {start:.3f}–{end:.3f}s."]
    if frames:
        notes.append(
            "Frames in order: " + ", ".join(f"{t:.3f}s" for t, _ in frames) + "."
        )
    elif video:
        notes.append("No video frames in this interval.")
    data = bytes(pcm[first * 2 : last * 2])
    if data:
        if sys.byteorder != "little":
            swapped = array("h", data)
            swapped.byteswap()
            data = swapped.tobytes()
        heard = start + first / _RATE
        notes.append(f"Audio: {heard:.3f}–{start + last / _RATE:.3f}s.")
        if recording:
            if heard >= 0.5:
                notes.append(f"Add {heard:.3f}s to the times you hear.")
            notes.append(
                "The sound stays attached for follow-up questions. "
                "If you can no longer hear it, Read the file again."
            )
    elif audio and not include_audio:
        notes.append("Audio omitted: this model only receives frames.")
    else:
        notes.append("No audio in this interval." if audio else "No audio track.")
    if more:
        resume = f"{end:.6f}".rstrip("0").rstrip(".")
        notes.append(f"Next: Read with start_seconds={resume}.")
    else:
        notes.append("End of media.")
    images = tuple(_jpeg(av, frame) for _, frame in frames)
    return " ".join(notes), images, data, recording


def read_media(
    stream: BinaryIO, suffix: str, arguments: dict[str, Any], *, include_audio: bool
) -> ToolOutcome:
    """Synchronous host callback for local and confined Read, run off the event loop."""
    start = arguments.get("start_seconds", 0)
    length = arguments.get("duration_seconds")
    if (
        type(start) not in (int, float)
        or not 0 <= start <= 10**9
        or (
            length is not None
            and (type(length) not in (int, float) or not 0.001 <= length <= MAX_RECORDING_SECONDS)
        )
    ):
        return ToolOutcome(
            text=(
                "Use nonnegative start_seconds and duration_seconds from 0.001 "
                f"to {_MAX_SECONDS} for video or {MAX_RECORDING_SECONDS} for audio."
            ),
            is_error=True,
        )
    try:
        import av
    except (ImportError, OSError):
        return ToolOutcome(
            text="Media Read needs PyAV (optional voice dependencies).", is_error=True
        )

    if not _DECODERS.acquire(blocking=False):
        return ToolOutcome(text="Media readers are busy. Retry shortly.", is_error=True)
    try:
        source = _Input(stream)
        # No probing for playlists, file or network protocols, or external references.
        with av.open(
            source,
            format=MEDIA_FORMATS[suffix],
            io_open=_deny_open,
            timeout=10,
            options={
                "protocol_whitelist": "none",
                "max_streams": "16",
                "threads": "1",
                "max_pixels": str(_MAX_PIXELS),
                "probesize": "4194304",
                "analyzeduration": "3000000",
            },
        ) as container:
            text, images, sound, recording = _decode(
                av, source, container, start, length, include_audio
            )
        if recording and sound:
            sound = _mp3(av, sound, source.deadline)
    except _ClipError as exc:
        return ToolOutcome(text=str(exc), is_error=True)
    except (av.FFmpegError, OSError, ValueError, RuntimeError, OverflowError, EOFError):
        return ToolOutcome(
            text="Cannot decode this media file or time range.", is_error=True
        )
    finally:
        _DECODERS.release()

    if sound:
        from fluid.tools.registry import ToolAudio

        audio = ToolAudio(
            data=base64.b64encode(sound).decode("ascii"), sample_rate=_RATE,
            media_type=RECORDING_TYPE if recording else PCM_TYPE,
        )
        return ToolOutcome(text=text, images=images, audio=(audio,))
    return ToolOutcome(text=text, images=images)

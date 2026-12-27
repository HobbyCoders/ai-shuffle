"""Limits for request-only audio: short PCM clips and whole recordings.

A clip is signed 16-bit little-endian mono PCM. A recording is a constant
bitrate MP3 that the host made from an audio file, so its size gives its length.
"""

import base64
from collections.abc import Callable, Iterable
from typing import Any, TypeVar

T = TypeVar("T")

PCM_RATE = 24_000
MAX_CLIPS = 4
CHATGPT_AUDIO_MODEL = "gpt-6.3-astra"
PCM_TYPE = "audio/pcm"
RECORDING_TYPE = "audio/mpeg"
RECORDING_BITRATE = 64_000
# Probed on the ChatGPT endpoint: it refuses a file over 20 minutes, and a
# request of 34 minutes in total. This leaves room for the PCM clips.
MAX_RECORDING_SECONDS = 19 * 60
_MAX_ENCODED = PCM_RATE * 2 * 12 * 4 // 3
# One second of slack for MP3 headers and encoder padding.
_MAX_RECORDING_ENCODED = RECORDING_BITRATE // 8 * (MAX_RECORDING_SECONDS + 1) * 4 // 3
UNSUPPORTED_AUDIO = "[Audio omitted: this provider or model does not support audio input.]"
INVALID_AUDIO = "[Audio omitted: expected up to 12 seconds of mono 24 kHz PCM16.]"
CLIPS_DROPPED = f"[Earlier audio omitted: only the last {MAX_CLIPS} clips are attached.]"
RECORDINGS_DROPPED = (
    f"[Older recordings are no longer attached: {MAX_RECORDING_SECONDS // 60} minutes fit at once. "
    "Read a file again to hear it.]"
)


def valid_pcm(data: str, sample_rate: int) -> bool:
    if sample_rate != PCM_RATE or not isinstance(data, str) or not 0 < len(data) <= _MAX_ENCODED:
        return False
    try:
        return len(base64.b64decode(data, validate=True)) % 2 == 0
    except ValueError:
        return False


def valid_audio(data: str, sample_rate: int, media_type: str) -> bool:
    if media_type != RECORDING_TYPE:
        return media_type == PCM_TYPE and valid_pcm(data, sample_rate)
    if sample_rate != PCM_RATE or not isinstance(data, str) or not 0 < len(data) <= _MAX_RECORDING_ENCODED:
        return False
    try:
        return bool(base64.b64decode(data, validate=True))
    except ValueError:
        return False


def recording_seconds(data: str) -> float:
    return len(data) * 3 / 4 / (RECORDING_BITRATE / 8)


def fit_audio(items: Iterable[T], sound: Callable[[T], Any] = lambda item: item) -> tuple[list[T], bool, bool]:
    """The newest items one request can carry, in order.

    PCM clips are limited by count and recordings by their total length, so
    neither pushes the other out. Also returns whether any clip, and any
    recording, had to go. ``sound`` finds the audio in an item.
    """
    kept: list[T] = []
    clips, seconds = 0, 0.0
    clips_dropped = recordings_dropped = False
    for item in reversed(list(items)):
        audio = sound(item)
        if audio.media_type != RECORDING_TYPE:
            clips += 1
            if clips > MAX_CLIPS:
                clips_dropped = True
                continue
        else:
            seconds += recording_seconds(audio.data)
            # The same second of MP3 padding valid_audio allows. Past the limit
            # every older recording goes, so what stays is the newest run.
            if seconds > MAX_RECORDING_SECONDS + 1:
                recordings_dropped = True
                continue
        kept.append(item)
    return kept[::-1], clips_dropped, recordings_dropped

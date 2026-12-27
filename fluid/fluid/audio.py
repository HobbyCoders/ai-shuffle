"""Limits for request-only audio: short PCM clips and whole recordings.

A clip is signed 16-bit little-endian mono PCM. A recording is a constant
bitrate MP3 that the host made from an audio file, so its size gives its length.
"""

import base64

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

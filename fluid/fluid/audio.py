"""Limits for transient signed 16-bit little-endian mono audio."""

import base64

PCM_RATE = 24_000
MAX_CLIPS = 4
CHATGPT_AUDIO_MODEL = "gpt-6.3-astra"
_MAX_ENCODED = PCM_RATE * 2 * 12 * 4 // 3
UNSUPPORTED_AUDIO = "[Audio omitted: this provider or model does not support audio input.]"
INVALID_AUDIO = "[Audio omitted: expected up to 12 seconds of mono 24 kHz PCM16.]"


def valid_pcm(data: str, sample_rate: int) -> bool:
    if sample_rate != PCM_RATE or not isinstance(data, str) or not 0 < len(data) <= _MAX_ENCODED:
        return False
    try:
        return len(base64.b64decode(data, validate=True)) % 2 == 0
    except ValueError:
        return False

"""Opt-in request tracing for every native provider.

Set ``FLUID_TRACE_REQUESTS=<dir>`` and each outbound model request body is
written to ``<dir>/<utc-timestamp>-<n>-<provider>.json`` before it is sent. The files are
the JSON the provider receives (media redacted), so prefix drift between two consecutive
requests (the usual cause of a missed prompt cache) can be diagnosed with a
plain diff. Nothing is written when the variable is unset.
"""

from __future__ import annotations

import itertools
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_counter = itertools.count(1)


def _without_media(value: Any) -> Any:
    """Trace structure, not transient samples or screenshots, across providers."""
    if isinstance(value, list):
        return [_without_media(item) for item in value]
    if isinstance(value, dict):
        if value.get("type") in ("input_audio", "input_image", "image_url", "image", "base64"):
            return {"type": value["type"], "data": "[omitted]"}
        return {k: _without_media(v) for k, v in value.items()}
    return value


def trace_request(provider: str, body: dict[str, Any]) -> None:
    target = os.environ.get("FLUID_TRACE_REQUESTS")
    if not target:
        return
    try:
        directory = Path(target)
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%f")
        path = directory / f"{stamp}-{next(_counter):04d}-{provider}.json"
        path.write_text(
            json.dumps(_without_media(body), indent=1, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
    except OSError:
        # Tracing must never break a model call.
        return

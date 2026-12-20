"""Static serving for the UI builds' content-hashed assets.

SvelteKit names every file under ``_app/immutable/`` after a hash of its
content, so a file at one of those paths never changes. Without a
Cache-Control header the browser has to guess how long it may keep one, and
after a worker update it revalidates each of the ~80 JS and CSS files on every
launch. ``HashedAssetFiles`` marks exactly those files as cacheable for a
year, so a repeat visit loads them from the browser cache with no request.
Everything else it serves (``version.json``, ``env.js``) keeps the old headers:
those files change from one build to the next.

Kill switch: ``AI_SHUFFLE_PERF_ASSET_CACHE=0`` (or false/off/no) sends the old
headers again, read per response. It cannot revoke files a browser already
cached under the year-long header; a new build's files have new names anyway.
"""
from __future__ import annotations

import os

from fastapi.staticfiles import StaticFiles

ASSET_CACHE_ENV = "AI_SHUFFLE_PERF_ASSET_CACHE"
IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"


def asset_cache_enabled() -> bool:
    return os.environ.get(ASSET_CACHE_ENV, "").strip().lower() not in ("0", "false", "off", "no")


def is_hashed_asset(path: str) -> bool:
    """Whether ``path`` (relative to an ``_app`` mount) names a content-hashed file.

    ``StaticFiles`` hands over an ``os.path.normpath`` result, so on Windows
    the separator is a backslash: both separators split. A path with an empty,
    ``.`` or ``..`` component is never treated as hashed.
    """
    parts = path.replace("\\", "/").split("/")
    return len(parts) > 1 and parts[0] == "immutable" and all(part not in ("", ".", "..") for part in parts)


class HashedAssetFiles(StaticFiles):
    """``StaticFiles`` for an ``_app`` folder: hashed files cache for a year."""

    cache_control = IMMUTABLE_CACHE_CONTROL

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.status_code in (200, 304) and is_hashed_asset(path) and asset_cache_enabled():
            response.headers["Cache-Control"] = self.cache_control
        return response

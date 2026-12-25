"""Static serving for the UI builds' content-hashed assets.

SvelteKit names every file under ``_app/immutable/`` after a hash of its
content, so a file at one of those paths never changes. Without a
Cache-Control header the browser has to guess how long it may keep one, and
after a worker update it revalidates each of the ~80 JS and CSS files on every
launch. ``HashedAssetFiles`` marks exactly those files as cacheable for a
year, so a repeat visit loads them from the browser cache with no request.
Everything else it serves (``version.json``, ``env.js``) keeps the old headers:
those files change from one build to the next.

The build also leaves a gzip copy next to each larger hashed text file
(frontend/scripts/precompress.mjs). A client that accepts gzip gets that copy,
so nothing is compressed per request and no other response is affected. A build
without copies serves the plain files as before.

Kill switch: ``AI_SHUFFLE_PERF_ASSET_CACHE=0`` (or false/off/no) sends the old
headers again, read per response. It cannot revoke files a browser already
cached under the year-long header; a new build's files have new names anyway.
"""
from __future__ import annotations

import os

from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException

ASSET_CACHE_ENV = "AI_SHUFFLE_PERF_ASSET_CACHE"
COMPRESSED_TYPES = (".js", ".mjs", ".css", ".json", ".svg")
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


def accepts_gzip(accept_encoding: str) -> bool:
    """Whether an Accept-Encoding header names gzip without refusing it (``q=0``)."""
    for item in accept_encoding.lower().split(","):
        name, _, quality = item.partition(";")
        if name.strip(" \t") in ("gzip", "x-gzip"):
            if not quality.strip(" \t"):
                return True
            try:
                return float(quality.partition("=")[2].strip(" \t")) > 0
            except ValueError:
                return False
    return False


class HashedAssetFiles(StaticFiles):
    """``StaticFiles`` for an ``_app`` folder: hashed files cache for a year and
    go out compressed when the client accepts it."""

    cache_control = IMMUTABLE_CACHE_CONTROL

    async def get_response(self, path, scope):
        if not is_hashed_asset(path):
            return await super().get_response(path, scope)
        if path.lower().endswith(".gz"):
            raise HTTPException(status_code=404)  # a copy only goes out in place of its original
        response = await self._compressed(path, scope) or await super().get_response(path, scope)
        if response.status_code in (200, 304):
            response.headers.add_vary_header("Accept-Encoding")
            if asset_cache_enabled():
                response.headers["Cache-Control"] = self.cache_control
        return response

    async def _compressed(self, path, scope):
        """The build's gzip copy of ``path``, or None to send the file itself.

        A range request gets the file itself: its offsets mean the original
        bytes. The copy's ETag differs from the original's (it hashes the size),
        so neither can validate the other.
        """
        headers = Headers(scope=scope)
        if (not path.endswith(COMPRESSED_TYPES) or "range" in headers
                or not accepts_gzip(headers.get("accept-encoding", ""))):
            return None
        try:
            # mimetypes reads "x.js.gz" as JavaScript, so the type stays right.
            response = await super().get_response(path + ".gz", scope)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            return None  # small file, or a build without copies
        if response.status_code == 200:
            response.headers["Content-Encoding"] = "gzip"
        return response

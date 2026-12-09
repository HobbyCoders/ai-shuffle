"""GitHubRead: GET-only GitHub API reads for a work duty with ``github.read``.

Built on the watch poller's ``gh api`` helper (``watch_sources.gh_api``): no
shell, no flags, the CLI's own sign-in. The tool accepts a plain API path and,
optionally, ``method: "GET"``. Anything else is refused before ``gh`` starts:
another method, a request body or field (``gh api`` turns ``-f``/``-F`` into a
POST), a header, a full URL, ``graphql`` (a POST endpoint that can mutate),
``..`` segments, placeholders or anything that could be read as a flag.

``problem`` is also called by the work-run fence
(``session_modes.WorkRunCeiling.check``), so a refused call never reaches the
handler. The run engine registers ``tools()`` for runs whose duty grants
``github.read``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

TOOL_NAME = "GitHubRead"
MAX_PATH_CHARS = 2000
MAX_RESULT_CHARS = 100_000

# segment(/segment)* with an optional ?query. Segments start with a letter or
# digit (so nothing reads as a flag) and hold only unreserved characters; the
# query adds the few separators GitHub's list parameters use. No scheme, host,
# braces, '@', whitespace or empty segments.
_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9._~-]*"
_PLAIN_PATH = re.compile(rf"/?{_SEGMENT}(?:/{_SEGMENT})*/?(?:\?[A-Za-z0-9._~%+=&,:-]*)?")

DESCRIPTION = (
    "Read from the GitHub REST API with the worker's GitHub CLI sign-in. GET only. "
    "path is a plain API path such as repos/OWNER/REPO/issues?state=open&per_page=20 "
    "or repos/OWNER/REPO/actions/runs?branch=main. No request bodies, fields, headers, "
    "full URLs or graphql."
)


def problem(args: Any) -> str | None:
    """Why ``args`` is not a GET of a plain API path, or None when it is."""
    if not isinstance(args, Mapping):
        return "arguments must be an object with a path"
    extra = sorted(str(key) for key in args if key not in ("path", "method"))
    if extra:
        return (
            "only path and method are accepted; request bodies, fields, headers and flags "
            f"are refused ({', '.join(extra)})"
        )
    method = args.get("method", "GET")
    if not isinstance(method, str) or method.strip().upper() != "GET":
        return "only GET is allowed"
    path = args.get("path")
    if not isinstance(path, str) or not path:
        return "path is required"
    if len(path) > MAX_PATH_CHARS:
        return "path is too long"
    if not _PLAIN_PATH.fullmatch(path):
        return "path must be a plain API path like repos/OWNER/REPO/issues"
    segments = path.split("?", 1)[0].strip("/").split("/")
    if any(segment in (".", "..") or set(segment) == {"."} for segment in segments):
        return "path may not contain '.' or '..' segments"
    if segments[0].lower() == "graphql":
        return "graphql is not a read endpoint"
    return None


async def read(args: Mapping[str, Any]) -> Any:
    """GET ``args["path"]``; ValueError when the request is refused or fails."""
    reason = problem(args)
    if reason:
        raise ValueError(reason)
    from app.core.watch_sources import gh_api

    return await gh_api(str(args["path"]).lstrip("/"))


def tools() -> list[Any]:
    """The GitHubRead tool, for a run's in-process tool server."""
    from app.mcp.inproc import tool

    def text(value: str) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": value}]}

    @tool(
        TOOL_NAME,
        DESCRIPTION,
        {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Plain API path, no host."},
                "method": {"type": "string", "enum": ["GET"]},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    )
    async def github_read(args: Any) -> dict[str, Any]:
        try:
            result = await read(args)
        except ValueError as exc:
            return dict(text(f"GitHubRead refused: {exc}"), is_error=True)
        body = json.dumps(result, ensure_ascii=False)
        if len(body) > MAX_RESULT_CHARS:
            body = body[:MAX_RESULT_CHARS] + "\n[truncated: narrow the request with per_page]"
        return text(body)

    return [github_read]

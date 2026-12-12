"""Google's own Workspace MCP servers (Gmail, Calendar, Drive), called by the app.

The app holds the owner's Google sign-in and calls Google's servers itself;
a model only ever sees the read and draft tools this package registers on the
``builtins`` tool server (``tools``), never Google's send, reply, forward,
trash, label, filter or update-draft tools, in any session.

Public interface for the slices that build on this one (keep it stable):

* :func:`call` — ``await call(service, tool, args) -> dict``. App-side only:
  it calls any tool Google offers (the send executor needs ``send_message``)
  and must never be handed to a model. Keyword ``toolset``: ``"self"``
  (default, ``/mcp/v1self``) or ``"full"`` (``/mcp/v1``, for the app's own
  send only; no model-facing tool can pass it). Raises
  :class:`GoogleNeedsSignIn`, :class:`GoogleWithheld`,
  :class:`GoogleNeedsApproval` (``-32021``: definitely not done),
  :class:`GoogleToolError` or another :class:`GoogleError`.
* :func:`status` — the grant's status, never a secret (sync; database read).
* :func:`mail_backend` — ``"google"`` or ``"connector"``: which family serves
  ``mail.read`` / ``mail.draft`` for a run (sync; database read).
* :func:`withheld` — ``(count, {reason: count})`` from a result's
  ``omittedContent``.

This module imports nothing heavy: ``app.core.session_modes`` reads the tool
names from :mod:`app.core.google_workspace.tools` at import time.
"""
from __future__ import annotations

from typing import Any, Mapping

SERVICES = ("gmail", "calendar", "drive")

#: Where the owner starts the sign-in (a relative link the agent can offer).
SIGN_IN_PATH = "/api/v1/google/sign-in"

_MESSAGES = {
    "not_signed_in": "Google is not signed in. Sign in from the desktop app at " + SIGN_IN_PATH + ".",
    "refused": "Google refused the saved sign-in. Sign in again at " + SIGN_IN_PATH + ".",
    "revoked": ("Google no longer accepts the saved sign-in (access was removed or it expired). Sign in again "
                "at " + SIGN_IN_PATH + "."),
    "client_changed": ("The Google sign-in client changed since this sign-in. Sign in again at "
                       + SIGN_IN_PATH + "."),
    "no_client": ("This worker has no Google sign-in client. Enter it in Settings > Plugins > Google app, "
                  "then sign in again."),
    "unreadable": "The saved Google sign-in cannot be read on this worker. Sign in again at " + SIGN_IN_PATH + ".",
    "unavailable": "Google could not be reached. Try again later.",
    "bad_response": "Google sent a response this app cannot use.",
    "forbidden": ("Google refused access. The sign-in may lack a permission, or the Google API for this "
                  "service is not enabled for the sign-in client."),
    "needs_approval": ("Google wants a person to approve this call, and the app cannot answer Google's "
                       "approval prompts."),
    "policy": "Google's or the Workspace admin's policy blocked this call.",
    "tool_error": "Google refused the call.",
    "unknown_service": "Unknown Google service.",
    "withheld": "Google withheld the results.",
    "signed_out_meanwhile": ("You signed out of Google while this sign-in was in progress, so it was not "
                             "saved. Start it again if you want to sign in."),
}


class GoogleError(Exception):
    """A refused Google step. ``reason`` is one of a fixed set and the message
    is fixed wording: never provider text, a code or a token."""

    def __init__(self, reason: str):
        if reason not in _MESSAGES:
            reason = "bad_response"
        self.reason = reason
        super().__init__(_MESSAGES[reason])


class GoogleNeedsSignIn(GoogleError):
    """No usable grant on this worker: the owner has to sign in (again)."""

    def __init__(self, reason: str = "not_signed_in"):
        super().__init__(reason)


class GoogleNeedsApproval(GoogleError):
    """Google refused the call because a person would have to approve it and
    this client declares no elicitation (JSON-RPC error ``-32021``,
    ``MissingRequiredClientCapability``). Google blocks the call before
    acting, so the action definitely did not happen."""

    def __init__(self) -> None:
        super().__init__("needs_approval")


class GoogleToolError(GoogleError):
    """Google answered the tool call with ``isError``. ``detail`` is Google's
    text, truncated: untrusted data for the model, never for a log."""

    def __init__(self, detail: str = ""):
        super().__init__("tool_error")
        self.detail = detail[:500]


class GoogleWithheld(GoogleError):
    """Google returned nothing readable on this page and withheld ``count``
    items (``reasons``: reason -> count). ``result`` is the parsed payload.

    Raised only when the page has no readable item and no ``nextPageToken``:
    a page with readable items comes back as a dict whose ``omittedContent``
    :func:`withheld` reads, and an empty page with a token means "keep paging".
    """

    def __init__(self, count: int, reasons: Mapping[str, int], result: Mapping[str, Any] | None = None):
        super().__init__("withheld")
        self.count = count
        self.reasons = dict(reasons)
        self.result = dict(result or {})


def withheld(result: Any) -> tuple[int, dict[str, int]]:
    """``(total, {reason: count})`` from Google's ``omittedContent``
    (``{"omittedReasonCounts": [{"reason": ..., "omittedCount": n}]}``)."""
    reasons: dict[str, int] = {}
    omitted = result.get("omittedContent") if isinstance(result, Mapping) else None
    entries = omitted.get("omittedReasonCounts") if isinstance(omitted, Mapping) else None
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, Mapping):
            continue
        try:
            count = int(entry.get("omittedCount") or 0)
        except (TypeError, ValueError):
            continue
        if count <= 0:
            continue
        reason = str(entry.get("reason") or "OMISSION_REASON_UNSPECIFIED")[:64]
        reasons[reason] = reasons.get(reason, 0) + count
    return sum(reasons.values()), reasons


async def call(service: str, tool: str, args: Mapping[str, Any] | None = None, *,
               toolset: str = "self") -> dict[str, Any]:
    """Call one of Google's tools with the owner's grant. App-side only.

    ``toolset="self"`` (default) is Google's ``/mcp/v1self`` endpoint, meant
    for hosts that cannot answer approval prompts; ``"full"`` is ``/mcp/v1``
    (where ``send_message`` lives). One forced token refresh on a 401.
    """
    from app.core.google_workspace import mcp_client

    return await mcp_client.call_tool(service, tool, dict(args or {}), toolset=toolset)


def status() -> dict[str, Any]:
    """The grant's status: signed in, as whom, which scopes and capabilities.
    Never a secret. Sync (database read): use ``run_sync`` from async code."""
    from app.core.google_workspace import grant

    return grant.status()


def mail_backend() -> str:
    """``"google"`` or ``"connector"`` for this run's mail. Sync (database
    read): use ``run_sync`` from async code."""
    from app.core.google_workspace import backend

    return backend.mail_backend()

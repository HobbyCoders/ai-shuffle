"""A fake Google for the dev loop: sign-in, tokens and the Workspace MCP servers.

    python -m scripts.devloop.fake_google --port 18995 --log PATH --point DIR [DIR ...]

Loopback only, plain HTTP, no real Google account and no network. It serves
what ``app.core.google_workspace`` calls when a disposable dev instance points
at it:

* ``GET /o/oauth2/v2/auth`` answers the consent screen at once: a redirect to
  the loopback ``redirect_uri`` with a one-time ``code`` and the same ``state``.
* ``POST /token`` (authorization code or refresh token), ``POST /revoke`` and
  ``GET /v1/userinfo`` (``owner@example.test``).
* ``POST /<service>/mcp/v1self`` and ``/mcp/v1`` for ``gmail``, ``calendar``
  and ``drive``: stateless JSON-RPC, plain JSON, no session id. ``tools/list``
  lists the repository's pinned tools plus Google's never-offered ones
  (annotated destructive); ``tools/call`` answers from canned data. A Gmail
  search whose query contains ``withheld`` comes back with four threads
  withheld under ``DATA_PROTECTION_POLICY``; any other search finds one
  readable inbound thread.

``--point DIR`` writes ``fake-google-url`` into each dev worker's directory (the
parent of its data directory, next to the launcher's ``.branch-preview``
marker). The app reads that file only on launcher-marked throwaway data
(``grant.dev_base``). Every request is appended to ``--log`` as JSON without
tokens or codes.
"""
from __future__ import annotations

import argparse
import json
import secrets
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

if __package__ in (None, ""):  # ``python scripts/devloop/fake_google.py``
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

SCHEMAS = Path(__file__).resolve().parents[2] / "app" / "core" / "google_workspace" / "schemas"
SERVICES = ("gmail", "calendar", "drive")
EMAIL = "owner@example.test"
WITHHELD = {"omittedReasonCounts": [{"reason": "DATA_PROTECTION_POLICY", "omittedCount": 4}]}
READABLE = {"threads": [{"id": "thread-1", "snippet": "Lunch on Friday? (fake inbound mail)"}],
            "resultCountEstimate": 1}


def _pinned(service: str) -> dict[str, Any]:
    return json.loads((SCHEMAS / f"{service}.json").read_text())


def _never(service: str) -> tuple[str, ...]:
    from app.core.google_workspace.tools import NEVER

    return tuple(NEVER[service])


class State:
    def __init__(self, log: Path | None) -> None:
        self.lock = threading.Lock()
        self.log = log
        self.codes: dict[str, str] = {}  # code -> scope
        self.refresh: dict[str, str] = {}  # refresh token -> scope
        self.access: set[str] = set()
        self.revoked = 0

    def record(self, entry: dict[str, Any]) -> None:
        if self.log is None:
            return
        with self.lock, self.log.open("a", encoding="utf-8") as out:
            out.write(json.dumps(entry) + "\n")


def _tool_result(service: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    if service == "gmail" and tool == "search_threads":
        if "withheld" in str(args.get("query") or ""):
            return {"threads": [], "omittedContent": WITHHELD}
        return READABLE
    if service == "gmail" and tool == "create_draft":
        return {"id": "draft-1", "threadId": args.get("threadId") or "thread-new"}
    return {"ok": True, "note": "fake data"}


def make_handler(state: State) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "FakeGoogle/1"

        def log_message(self, *_args: Any) -> None:  # quiet; the JSON log has it
            return

        def _json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> bytes:
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def do_GET(self) -> None:
            parts = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(parts.query).items()}
            if parts.path == "/o/oauth2/v2/auth":
                target = urlsplit(query.get("redirect_uri", ""))
                if target.scheme != "http" or target.hostname not in ("localhost", "127.0.0.1"):
                    self._json(400, {"error": "redirect_uri_mismatch"})
                    return
                code = secrets.token_urlsafe(16)
                with state.lock:
                    state.codes[code] = query.get("scope", "")
                state.record({"path": parts.path, "scope": query.get("scope", ""),
                              "redirect_uri": query.get("redirect_uri", ""),
                              "access_type": query.get("access_type"), "prompt": query.get("prompt"),
                              "pkce": query.get("code_challenge_method")})
                location = query["redirect_uri"] + "?" + urlencode({"code": code, "state": query.get("state", "")})
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if parts.path == "/v1/userinfo":
                token = self.headers.get("Authorization", "").removeprefix("Bearer ")
                state.record({"path": parts.path, "authorized": token in state.access})
                if token not in state.access:
                    self._json(401, {"error": "invalid_token"})
                    return
                self._json(200, {"email": EMAIL, "email_verified": True})
                return
            self._json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            parts = urlsplit(self.path)
            raw = self._body()
            if parts.path == "/token":
                form = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
                grant_type = form.get("grant_type")
                with state.lock:
                    if grant_type == "authorization_code" and form.get("code") in state.codes:
                        scope = state.codes.pop(form["code"])
                        refresh = "fake-refresh-" + secrets.token_urlsafe(16)
                        state.refresh[refresh] = scope
                    elif grant_type == "refresh_token" and form.get("refresh_token") in state.refresh:
                        scope, refresh = state.refresh[form["refresh_token"]], None
                    else:
                        scope = None
                    access = "fake-access-" + secrets.token_urlsafe(16)
                    if scope is not None:
                        state.access.add(access)
                state.record({"path": parts.path, "grant_type": grant_type, "ok": scope is not None,
                              "client_secret_sent": bool(form.get("client_secret")),
                              "pkce_verifier_sent": bool(form.get("code_verifier"))})
                if scope is None:
                    self._json(400, {"error": "invalid_grant"})
                    return
                payload = {"access_token": access, "expires_in": 3599, "scope": scope, "token_type": "Bearer"}
                if refresh:
                    payload["refresh_token"] = refresh
                self._json(200, payload)
                return
            if parts.path == "/revoke":
                token = {k: v[0] for k, v in parse_qs(raw.decode()).items()}.get("token", "")
                with state.lock:
                    known = state.refresh.pop(token, None) is not None
                    state.revoked += 1
                state.record({"path": parts.path, "known_refresh_token": known})
                self._json(200, {})
                return
            segments = parts.path.strip("/").split("/")
            if len(segments) == 3 and segments[0] in SERVICES and segments[1] == "mcp" \
                    and segments[2] in ("v1self", "v1"):
                self._mcp(segments[0], segments[2], raw)
                return
            self._json(404, {"error": "not_found"})

        def _mcp(self, service: str, toolset: str, raw: bytes) -> None:
            token = self.headers.get("Authorization", "").removeprefix("Bearer ")
            body = json.loads(raw or b"{}")
            method = body.get("method")
            params = body.get("params") or {}
            entry = {"path": f"/{service}/mcp/{toolset}", "method": method,
                     "protocol": self.headers.get("MCP-Protocol-Version"),
                     "session_id_sent": "Mcp-Session-Id" in self.headers,
                     "authorized": token in state.access}
            if method == "tools/call":
                entry["tool"], entry["arguments"] = params.get("name"), params.get("arguments")
            state.record(entry)
            if token not in state.access:
                self._json(401, {"error": "invalid_token"})
                return
            if method == "tools/list":
                pinned = _pinned(service)["tools"]
                listed = [{"name": name, "description": "Google's own words (never shown to a model)",
                           "inputSchema": spec["inputSchema"], "annotations": spec["annotations"]}
                          for name, spec in pinned.items()]
                listed += [{"name": name, "inputSchema": {"type": "object"},
                            "annotations": {"readOnlyHint": False, "destructiveHint": True}}
                           for name in _never(service)]
                self._json(200, {"jsonrpc": "2.0", "id": body.get("id"), "result": {"tools": listed}})
                return
            if method == "tools/call":
                result = _tool_result(service, str(params.get("name")), params.get("arguments") or {})
                self._json(200, {"jsonrpc": "2.0", "id": body.get("id"), "result": {
                    "content": [{"type": "text", "text": json.dumps(result)}], "structuredContent": result}})
                return
            self._json(200, {"jsonrpc": "2.0", "id": body.get("id"),
                             "error": {"code": -32601, "message": "Method not found"}})

    return Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--log", type=Path)
    parser.add_argument("--point", type=Path, nargs="*", default=[],
                        help="Dev worker directories to point at this fake (writes fake-google-url)")
    args = parser.parse_args(argv)
    state = State(args.log)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(state))
    url = f"http://127.0.0.1:{server.server_address[1]}"
    for directory in args.point:
        if not (directory / ".branch-preview").is_file():
            parser.error(f"{directory} has no dev-loop marker; refusing to point it at a fake Google")
        (directory / "fake-google-url").write_text(url + "\n")
    print(url, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for directory in args.point:
            (directory / "fake-google-url").unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

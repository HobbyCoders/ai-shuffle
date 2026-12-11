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
  readable inbound thread plus any added below, honouring ``after:<epoch>``.
  Drafts are kept: ``create_draft``, ``get_draft`` (FULL_CONTENT or RAW) and
  ``send_message`` by ``draftId``, which removes the draft as Gmail does, so a
  second send of the same id fails. RAW is refused for a draft with
  attachments, in Google's words; a draft with an HTML part comes back as a
  multipart RAW. A sent draft becomes a ``SENT`` message on its thread, found
  by ``in:sent after:<epoch>``.
* Test controls (loopback, no token): ``POST /_fake/inbound``
  ``{"sender", "subject", "body", "count"}`` adds ``count`` (default 1)
  inbound threads; ``POST /_fake/drafts/<id>`` edits a draft as the owner
  would in Gmail: ``{"body", "htmlBody", "attachments", "to", "from",
  "headers"}`` (``from`` and ``headers`` shape only the RAW copy, as a Send As
  alias or a Reply-To would), or ``{"discard": true}`` deletes it;
  ``POST /_fake/send`` ``{"stall": seconds}`` makes every ``send_message``
  answer that late, with a 503 and the draft left unsent (0 turns it off),
  and ``{"error": text}`` makes it answer an ``isError`` result with that
  text, the draft left unsent ("" turns it off);
  ``GET /_fake/state`` lists threads, drafts and sends.

``--point DIR`` writes ``fake-google-url`` into each dev worker's directory (the
parent of its data directory, next to the launcher's ``.branch-preview``
marker). The app reads that file only on launcher-marked throwaway data
(``grant.dev_base``). Every request is appended to ``--log`` as JSON without
tokens or codes.
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import secrets
import time
from email.message import EmailMessage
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
RAW_REFUSED = "RAW format is only supported for body-only drafts without attachments or non-body MIME parts."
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
        now_ms = int(time.time() * 1000)
        self.threads: dict[str, dict[str, Any]] = {"thread-1": _thread("thread-1", "msg-1", now_ms, {
            "sender": "friend@example.com", "subject": "Lunch on Friday?",
            "body": "Lunch on Friday? (fake inbound mail)"})}
        self.drafts: dict[str, dict[str, Any]] = {}
        self.sent: list[dict[str, Any]] = []
        self.serial = 1
        self.send_stall = 0.0  # Seconds a send_message waits before answering (0: at once).
        self.send_error = ""  # Text of an isError reply every send_message gets ("": none).

    def record(self, entry: dict[str, Any]) -> None:
        if self.log is None:
            return
        with self.lock, self.log.open("a", encoding="utf-8") as out:
            out.write(json.dumps(entry) + "\n")


def _thread(thread_id: str, message_id: str, at_ms: int, mail: dict[str, Any]) -> dict[str, Any]:
    message = {"id": message_id, "threadId": thread_id, "internalDate": str(at_ms),
               "sender": str(mail.get("sender") or "someone@example.com"),
               "toRecipients": [EMAIL], "subject": str(mail.get("subject") or "(no subject)"),
               "snippet": str(mail.get("body") or "")[:80], "plaintextBody": str(mail.get("body") or ""),
               "labelIds": ["INBOX", "UNREAD"]}
    return {"id": thread_id, "messages": [message], "messageCount": 1}


def _raw(draft: dict[str, Any]) -> str:
    message = EmailMessage()
    message["From"] = draft.get("from") or EMAIL
    message["To"] = ", ".join(draft["toRecipients"])
    if draft["ccRecipients"]:
        message["Cc"] = ", ".join(draft["ccRecipients"])
    if draft["bccRecipients"]:
        message["Bcc"] = ", ".join(draft["bccRecipients"])
    message["Subject"] = draft["subject"]
    for name, value in (draft.get("headers") or {}).items():
        message[name] = value
    message.set_content(draft["plaintextBody"])
    if draft.get("htmlBody"):
        message.add_alternative(draft["htmlBody"], subtype="html")
    return base64.urlsafe_b64encode(message.as_bytes()).decode().rstrip("=")


class ToolError(Exception):
    """Answered as an MCP result with ``isError`` (Google's own wording)."""


class Stall(Exception):
    """Answer only after this many seconds (outside the state lock)."""


def _tool_result(state: State, service: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    if service != "gmail":
        return {"ok": True, "note": "fake data"}
    with state.lock:
        if tool == "search_threads":
            query = str(args.get("query") or "")
            if "withheld" in query:
                return {"threads": [], "omittedContent": WITHHELD}
            after = re.search(r"after:(\d+)", query)
            floor = int(after.group(1)) * 1000 if after else 0
            if "in:sent" in query:
                found = [t for t in state.threads.values()
                         if any("SENT" in m["labelIds"] and int(m["internalDate"]) >= floor for m in t["messages"])]
                return {"threads": [{"id": t["id"]} for t in found[::-1]][:int(args.get("pageSize") or 20)]}
            found = [t for t in state.threads.values() if int(t["messages"][-1]["internalDate"]) >= floor]
            size = int(args.get("pageSize") or 50)
            token = str(args.get("pageToken") or "")
            if token and not token.isdigit():
                raise ToolError("Invalid page token.")
            start = int(token or 0)
            if found and (len(found) > size or start):
                newest = found[::-1]
                page = {"threads": newest[start:start + size], "resultCountEstimate": len(found)}
                if start + size < len(newest):
                    page["nextPageToken"] = str(start + size)
                return page
            if not found and not after:
                return READABLE
            return {"threads": found[::-1], "resultCountEstimate": len(found)}
        if tool == "get_thread":
            thread = state.threads.get(str(args.get("threadId") or ""))
            if thread is None:
                raise ToolError("Requested entity was not found.")
            return thread
        if tool == "create_draft":
            state.serial += 1
            n = state.serial
            reply_to = str(args.get("replyToMessageId") or "")
            thread_id = next((t["id"] for t in state.threads.values()
                              if any(m["id"] == reply_to for m in t["messages"])), f"thread-new-{n}")
            draft = {"id": f"draft-{n}", "messageId": f"msg-draft-{n}", "threadId": thread_id,
                     "toRecipients": list(args.get("to") or []), "ccRecipients": list(args.get("cc") or []),
                     "bccRecipients": list(args.get("bcc") or []), "subject": str(args.get("subject") or ""),
                     "plaintextBody": str(args.get("body") or ""), "htmlBody": "", "attachments": [],
                     "labelIds": ["DRAFT"]}
            state.drafts[draft["id"]] = draft
            return draft
        if tool == "get_draft":
            draft = state.drafts.get(str(args.get("draftId") or ""))
            if draft is None:
                raise ToolError("Requested entity was not found.")
            if args.get("messageFormat") == "RAW":
                if draft["attachments"]:
                    raise ToolError(RAW_REFUSED)
                return {"id": draft["id"], "raw": _raw(draft)}
            return {k: v for k, v in draft.items() if k not in ("attachments", "from", "headers")}
        if tool == "send_message" and args.get("draftId") and state.send_stall:
            # Google takes longer than the app waits: the draft stays, nothing is sent.
            raise Stall(state.send_stall)
        if tool == "send_message" and args.get("draftId") and state.send_error:
            raise ToolError(state.send_error)  # An unclassified tool error; the draft stays.
        if tool == "send_message" and args.get("draftId"):
            draft = state.drafts.pop(str(args["draftId"]), None)
            if draft is None:
                raise ToolError("Requested entity was not found.")
            state.serial += 1
            sent = {"id": f"sent-{state.serial}", "threadId": draft["threadId"], "labelIds": ["SENT"]}
            state.sent.append({**sent, "draft_id": draft["id"], "subject": draft["subject"],
                               "body": draft["plaintextBody"]})
            message = {"id": sent["id"], "threadId": draft["threadId"], "internalDate": str(int(time.time() * 1000)),
                       "sender": EMAIL, "toRecipients": draft["toRecipients"], "subject": draft["subject"],
                       "plaintextBody": draft["plaintextBody"], "labelIds": ["SENT"]}
            thread = state.threads.setdefault(draft["threadId"], {"id": draft["threadId"], "messages": [],
                                                                  "messageCount": 0})
            thread["messages"].append(message)
            thread["messageCount"] = len(thread["messages"])
            return sent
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
            if parts.path == "/_fake/state":
                with state.lock:
                    self._json(200, {"threads": sorted(state.threads), "drafts": state.drafts,
                                     "sent": state.sent})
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
            if parts.path == "/_fake/inbound":
                mail = json.loads(raw or b"{}")
                count = max(1, min(int(mail.get("count") or 1), 1000))
                with state.lock:
                    at_ms = int(time.time() * 1000)
                    for _ in range(count):
                        state.serial += 1
                        n = state.serial
                        state.threads[f"thread-{n}"] = _thread(f"thread-{n}", f"msg-{n}", at_ms, mail)
                state.record({"path": parts.path, "thread": f"thread-{n}", "count": count})
                self._json(200, {"thread_id": f"thread-{n}", "message_id": f"msg-{n}", "count": count})
                return
            if parts.path == "/_fake/send":
                control = json.loads(raw or b"{}")
                with state.lock:
                    state.send_stall = max(0.0, min(float(control.get("stall") or 0), 600.0))
                    state.send_error = str(control.get("error") or "")[:200]
                answer = {"stall": state.send_stall, "error": state.send_error}
                state.record({"path": parts.path, **answer})
                self._json(200, answer)
                return
            if parts.path.startswith("/_fake/drafts/"):
                change = json.loads(raw or b"{}")
                with state.lock:
                    draft_id = parts.path.rsplit("/", 1)[1]
                    draft = state.drafts.get(draft_id)
                    if draft is not None and change.get("discard"):
                        state.drafts.pop(draft_id)
                    elif draft is not None:
                        if "body" in change:
                            draft["plaintextBody"] = str(change["body"])
                        if "htmlBody" in change:
                            draft["htmlBody"] = str(change["htmlBody"])
                        if "attachments" in change:
                            draft["attachments"] = [str(name) for name in change["attachments"]]
                        if "to" in change:
                            draft["toRecipients"] = [str(to) for to in change["to"]]
                        if "from" in change:
                            draft["from"] = str(change["from"])
                        if "headers" in change:
                            draft["headers"] = {str(k): str(v) for k, v in dict(change["headers"]).items()}
                state.record({"path": parts.path, "edited": draft is not None,
                              "discarded": bool(draft is not None and change.get("discard"))})
                self._json(200 if draft is not None else 404, {"edited": draft is not None})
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
                try:
                    result = _tool_result(state, service, str(params.get("name")), params.get("arguments") or {})
                except ToolError as exc:
                    self._json(200, {"jsonrpc": "2.0", "id": body.get("id"), "result": {
                        "content": [{"type": "text", "text": str(exc)}], "isError": True}})
                    return
                except Stall as stall:
                    state.record({"path": "/_fake/send-stalled", "seconds": float(stall.args[0])})
                    time.sleep(float(stall.args[0]))
                    self._json(503, {"error": "unavailable"})
                    return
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

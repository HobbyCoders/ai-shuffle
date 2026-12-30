"""Pages an agent shows inline in its chat (the ``ShowPage`` tool).

The app keeps a snapshot of the page in the artifact store, owned by the chat,
so the page outlives the file or worktree it came from. The chat renders the
stored bytes only inside the sandboxed ``srcdoc`` frame every HTML preview uses
(``frontend/src/lib/components/chat/HtmlArtifactFrame.svelte``); opened as a
URL, ``app.api.artifacts`` sends them as a download, never as a page.

``read_page_file`` is the only way a file reaches the store. The tool never
asks the owner, so it reads less than the chat's own Read may: regular files in
the folders the chat works in, minus everything a rule would refuse or ask for.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

TOOL_NAME = "ShowPage"
REGISTERED_NAME = f"mcp__builtins__{TOOL_NAME}"
# The spellings a transcript records: the native engine's, and the one the
# claude CLI and Antigravity use for the app's bundled server. Another MCP
# server's tool of the same name is not this one.
_RECORDED_NAMES = frozenset({REGISTERED_NAME, f"mcp__fluid_bundled__{REGISTERED_NAME}"})

# The frontend refuses to render more (MAX_HTML_PREVIEW_BYTES, htmlPreview.ts).
MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_TITLE_CHARS = 120
_PAGE_SUFFIXES = (".html", ".htm")

# What the transcript keeps of inline ``html``: the page itself is in the
# artifact store. The same size and marker as ``sessions_helpers`` caps with,
# so its own pass leaves this text alone.
_DISPLAY_HTML_CHARS = 2000

_MAX_BLOCKED = 8
_MAX_BLOCKED_CHARS = 160


class PageError(ValueError):
    """A page that cannot be shown; the text tells the agent what to do."""


@dataclass(frozen=True)
class PageFiles:
    """Which files the chat's ``path`` pages may come from.

    ``chat_lane``: a chat without a project, whose reader is confined to its
    uploads (and, for the owner's coordinating chat, to registered projects).
    ``folders``: the extra folders a project chat was given (``add_dirs``),
    read when a page is shown.
    """

    readable: bool = True
    chat_lane: bool = False
    owner_coordinator: bool = False
    folders: Callable[[], Iterable[Any]] = tuple


def is_show_page(tool_name: Any) -> bool:
    """Whether ``tool_name`` is ShowPage under any engine's spelling."""
    return tool_name in _RECORDED_NAMES


def reads_files(session_mode: str, allowed: Optional[Iterable[str]],
                disallowed: Optional[Iterable[str]]) -> bool:
    """Whether a chat with these tool lists has its lane's file reader: ``Read``
    in a project, ``Read`` or the broker that stands in for it without one. A
    deny under any of the reader's names counts in both."""
    from app.core.session_modes import CHAT_MODE_READ_TOOLS
    from app.core.tool_access import matches_any, tool_permitted

    readers = CHAT_MODE_READ_TOOLS if session_mode == "chat" else ("Read",)
    denied = any(matches_any(name, disallowed or ())
                 for name in (*CHAT_MODE_READ_TOOLS, "mcp__fluid_bundled__mcp__attachments__Read"))
    return not denied and any(tool_permitted(name, allowed) for name in readers)


def display_input(tool_name: Any, tool_input: Any) -> Any:
    """``tool_input`` as the transcript records it: a long inline page is cut,
    because the reader is sent the stored page itself."""
    if not is_show_page(tool_name) or not isinstance(tool_input, dict):
        return tool_input
    html = tool_input.get("html")
    if not isinstance(html, str) or len(html) <= _DISPLAY_HTML_CHARS:
        return tool_input
    return {**tool_input,
            "html": f"{html[:_DISPLAY_HTML_CHARS]}\n\n[... truncated - {len(html) // 1024}KB total]"}


# ── Reading a file ──────────────────────────────────────────────────────────


def _project_root(path: Path, folders: Iterable[Any]) -> Path:
    for folder in folders:
        if not folder:
            continue
        root = Path(str(folder)).resolve()
        # A chat opened on a drive root would make every file its own.
        if root != Path(root.anchor) and path.is_relative_to(root):
            return root
    raise PageError(
        "path must be inside this chat's working folder or its scratch folder. "
        "Pass the page as html instead."
    )


def _read_rules(cwd: str) -> list:
    """The settings files' permission rules for a chat working in ``cwd``:
    fluid's own stack, then the ``.claude`` files the claude CLI reads."""
    import json

    from fluid.context.settings_stack import load_settings_stack, permission_rules, project_dirs

    rules = permission_rules(load_settings_stack(cwd))
    for base in (Path.home(), *project_dirs(cwd)):
        for name in ("settings.json", "settings.local.json"):
            try:
                loaded = json.loads((base / ".claude" / name).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue  # Missing or unreadable: the CLI has no rules from it either.
            for rule in permission_rules(loaded) if isinstance(loaded, dict) else ():
                pattern = rule.input_globs.get("file_path", "")
                # The CLI's anchors: //absolute, ~/home and /beside-the-settings.
                if pattern.startswith("//"):
                    pattern = pattern[1:]
                elif pattern.startswith("~/"):
                    pattern = (Path.home() / pattern[2:]).as_posix()
                elif pattern.startswith("/"):
                    pattern = base.as_posix() + pattern
                rules.append(replace(rule, input_globs={**rule.input_globs, "file_path": pattern})
                             if pattern else rule)
    return rules


def _refused_by_rule(path: Path, spelled: str, *, cwd: Optional[str], owner_coordinator: bool,
                     session_id: Optional[str], profile_id: Optional[str]) -> bool:
    """Whether a rule would refuse this Read, or ask about it: a credential
    path, the settings files' ``permissions``, a Deny saved for this chat, its
    agent or a chat above it, or, in the owner's coordinating chat, a read the
    app asks the owner about."""
    from app.core import background_permissions
    from app.core.permission_handler import permission_handler
    from app.core.provider.delegated_saved_rules import saved_rule_decision
    from app.core.provider_agent_approvals import lineage
    from fluid.permissions.rules import match_rule
    from fluid.tools.hardening import is_sensitive_path

    spellings = list(dict.fromkeys((spelled, str(path))))
    if any(is_sensitive_path(name) for name in spellings):
        return True
    if owner_coordinator:
        from app.core.coordinator_files import roots
        from app.core.session_modes import chat_uploads_dir

        scope = {"roots": [str(root) for root in roots()], "cwd": str(chat_uploads_dir())}
        if any(background_permissions.level("Read", {"file_path": name}, scope) != background_permissions.LOW
               for name in spellings):
            return True
    rules = [rule for rule in (_read_rules(cwd) if cwd else ()) if rule.decision != "allow"]
    for name in spellings:
        call = {"file_path": name}
        if match_rule(rules, "Read", call, cwd=cwd) is not None:
            return True
        if saved_rule_decision(session_id, profile_id, "Read", call) == "deny":
            return True
        denying = permission_handler.sessions_denying("Read", call)
        if session_id and denying and denying.intersection(lineage(session_id)):
            return True
    return False


def read_page_file(raw: str, files: PageFiles, *, cwd: Optional[str],
                   session_id: Optional[str], profile_id: Optional[str]) -> bytes:
    """The bytes of an .html file this chat may read. Blocking."""
    from app.core.confined_files import open_attachment
    from app.core.session_modes import chat_uploads_dir, session_edit_roots

    if not files.readable:
        raise PageError("This chat cannot read files. Pass the page as html instead.")
    try:
        spelled = Path(raw)
        if files.chat_lane:
            base = chat_uploads_dir()
        elif cwd:
            base = Path(cwd)
        else:
            raise PageError("This chat has no working folder. Pass the page as html instead.")
        path = (spelled if spelled.is_absolute() else base / spelled).resolve()
        if path.suffix.lower() not in _PAGE_SUFFIXES or spelled.suffix.lower() not in _PAGE_SUFFIXES:
            raise PageError("path must be an .html or .htm file.")
        if not files.chat_lane:
            root = _project_root(path, [cwd, *session_edit_roots(session_id, cwd, files.folders())()])
        elif files.owner_coordinator:
            from app.core.coordinator_files import authorized_path
            from app.core.session_orchestration import is_owner_session

            if not is_owner_session(session_id):
                raise PageError("This chat cannot read files. Pass the page as html instead.")
            try:
                root, path = authorized_path(str(path))
            except ValueError as exc:
                raise PageError(f"{exc} Pass the page as html instead.") from None
        else:
            root = chat_uploads_dir()
            if not path.is_relative_to(root):
                raise PageError("This chat can only read files attached to it. Pass the page as html instead.")
        if _refused_by_rule(path, raw, cwd=cwd, owner_coordinator=files.owner_coordinator,
                            session_id=session_id, profile_id=profile_id):
            raise PageError("A permission rule keeps this chat from reading that file. Nothing was shown.")
        # Opened through the confined reader: a link swapped in after the
        # checks above reaches nothing outside the folder.
        with open_attachment(root, path) as stream:
            return stream.read(MAX_PAGE_BYTES + 1)
    except PageError:
        raise
    except FileNotFoundError:
        raise PageError(f"No file at {raw}. Check the path, or pass the page as html.") from None
    except (OSError, ValueError, RuntimeError):
        raise PageError(
            f"Could not read {raw}: it must be a regular .html file. Pass the page as html instead."
        ) from None


# ── What the sandbox will not load ──────────────────────────────────────────

# These run over whole pages an agent may have copied from anywhere: none may
# try the same characters twice (``\s*\(?\s*``) or scan on past the next match.
_CSS_REFERENCE = re.compile(
    r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^()"'\s]+))\s*\)|@import\s+(?:"([^"]*)"|'([^']*)')""", re.I)
_SCRIPT_REFERENCE = re.compile(
    r"""(?:\bfrom\s*|\bimport\s*(?:\(\s*)?|\bimportScripts\s*\(\s*|\bfetch\s*\(\s*|"""
    r"""\bnew\s+(?:WebSocket|EventSource|Worker)\s*\(\s*)["'`]([^"'`\s]+)["'`]""")
# Lengths that follow the frame's height, outside comments and strings.
_CSS_NOT_VALUES = re.compile(r"""/\*.*?(?:\*/|\Z)|"[^"]*"|'[^']*'""", re.S)
_VIEWPORT_HEIGHT = re.compile(r"(?<![\w.#-])[-+]?(?:\d+(?:\.\d*)?|\.\d+)[sdl]?v(?:h|b|max)\b", re.I)
_LOADING_ATTRIBUTES = {
    "script": ("src",), "img": ("src", "srcset"), "source": ("src", "srcset"),
    "video": ("src", "poster"), "audio": ("src",), "track": ("src",), "iframe": ("src",),
    "embed": ("src",), "object": ("data",), "input": ("src",),
    "image": ("href", "xlink:href"), "use": ("href", "xlink:href"),
}
# Tags and text runs read before the check stops looking: far more than a real
# page has, and a fraction of a second of parsing.
_MAX_PIECES = 50_000
_LOADING_LINKS = frozenset({"stylesheet", "preload", "modulepreload"})


class _References(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: list[str] = []
        self.viewport_height = False
        self._inside = ""
        self._pieces = 0

    def _count(self) -> None:
        self._pieces += 1
        if self._pieces > _MAX_PIECES:
            raise OverflowError

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        self._count()
        values = {name: value or "" for name, value in attrs}
        names = _LOADING_ATTRIBUTES.get(tag, ())
        if tag == "link" and _LOADING_LINKS & set(values.get("rel", "").lower().split()):
            names = ("href",)
        for name in names:
            value = values.get(name, "").strip()
            if name == "srcset" and not value.lower().startswith("data:"):
                self.found.extend(part.split()[0] for part in value.split(",") if part.strip())
            elif value:
                self.found.append(value)
        self._css(values.get("style", ""))
        self._inside = tag if tag in ("style", "script") else ""

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        self.handle_starttag(tag, attrs)
        self._inside = ""

    def handle_endtag(self, tag: str) -> None:
        self._inside = ""

    def handle_data(self, data: str) -> None:
        self._count()
        if self._inside == "style":
            self._css(data)
        elif self._inside == "script":
            self.found.extend(_SCRIPT_REFERENCE.findall(data))

    def _css(self, text: str) -> None:
        for match in _CSS_REFERENCE.findall(text):
            self.found.extend(part for part in match if part)
        if _VIEWPORT_HEIGHT.search(_CSS_NOT_VALUES.sub(" ", text)):
            self.viewport_height = True


def page_problems(html: str) -> tuple[list[str], bool]:
    """What will not work in the chat's frame. First the scripts, styles, images,
    fonts and requests ``html`` names that the sandbox will not load: everything
    but inline ``data:``/``blob:`` content and references inside the page. Then
    whether its CSS uses viewport-height units, which chase a frame that fits
    the page. Best effort; it never fails a page."""
    parser = _References()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001 - a page the parser rejects, or gives up on, may still render
        pass
    kept = dict.fromkeys(
        ref[:_MAX_BLOCKED_CHARS] for ref in (found.strip() for found in parser.found)
        if ref and not ref.startswith("#") and not ref.lower().startswith(("data:", "blob:", "about:"))
    )
    return list(kept), parser.viewport_height


# ── Storing ─────────────────────────────────────────────────────────────────


def store_page(session_id: str, data: bytes) -> str:
    """Keep ``data`` as a page of this chat and return its content hash. Blocking.

    The ``artifact.created`` event is what lets this chat's readers fetch the
    bytes when another chat stored the same page first, and what a fork copies
    (``app.core.artifact_access``). Its id is stable, so showing one page twice
    records it once.
    """
    from app.core.artifact_store import store_bytes
    from app.core.config import settings
    from app.db.session_events import append_events_with_lock_retry

    row = store_bytes(data, mime="text/html", filename="page.html", created_by_session=session_id,
                      runner_id=settings.effective_instance_id)
    digest = row["hash"]
    append_events_with_lock_retry(session_id, [_reference(session_id, digest, {
        "hash": digest, "mime": "text/html", "size": len(data), "filename": "page.html"})])
    return digest


_PAGE_ID = re.compile(r"""page_id\W{1,16}([0-9a-f]{64})(?![0-9a-f])""")


def carry_page_references(source_session_id: str, dest_session_id: str, entries: Iterable[dict]) -> None:
    """Let a fork read the pages shown in the part of the chat it kept. Blocking.

    ``entries`` are the fork's own transcript entries. A page is carried only
    when the source chat holds a reference to it: a hash in a transcript is no
    grant by itself.
    """
    import json

    from app.db.base import get_db
    from app.db.session_events import append_events_with_lock_retry

    calls: set[str] = set()
    pages: dict[str, None] = {}
    for entry in entries:
        content = (entry.get("message") or {}).get("content")
        for block in content if isinstance(content, list) else ():
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and is_show_page(block.get("name")):
                calls.add(block.get("id"))
            elif (block.get("type") == "tool_result" and block.get("tool_use_id") in calls
                  and not block.get("is_error")):
                found = _PAGE_ID.search(json.dumps(block.get("content")))
                if found:
                    pages[found[1]] = None
    events = []
    with get_db() as conn:
        cursor = conn.cursor()
        for digest in pages:
            cursor.execute("SELECT payload FROM session_events WHERE session_id=%s "
                           "AND event_type='artifact.created' AND payload ->> 'hash'=%s LIMIT 1",
                           (source_session_id, digest))
            row = cursor.fetchone()
            if row is not None:
                payload = row["payload"]
                events.append(_reference(dest_session_id, digest,
                                         json.loads(payload) if isinstance(payload, str) else payload))
    if events:
        append_events_with_lock_retry(dest_session_id, events)


def _reference(session_id: str, digest: str, payload: dict) -> dict:
    return {"id": f"show-page:{session_id}:{digest}", "type": "artifact.created", "payload": payload}


def show_page(args: dict, files: PageFiles, *, cwd: Optional[str], session_id: str,
              profile_id: Optional[str]) -> dict:
    """Validate and store one page; the tool's result payload. Blocking."""
    def given(name: str) -> str:
        value = args.get(name)
        if value is not None and not isinstance(value, str):
            raise PageError(f"{name} must be text.")
        return value or ""

    if not " ".join(given("title").split()):
        raise PageError("title is required: a few words naming the page.")
    html, path = given("html"), given("path").strip()
    # A blank argument beside the real one is an agent filling in the schema.
    if html.strip() and path:
        raise PageError("Pass html or path, not both.")
    if path:
        data = read_page_file(path, files, cwd=cwd, session_id=session_id, profile_id=profile_id)
    elif html.strip():
        data = html.encode("utf-8", errors="replace")
    else:
        raise PageError("The page is empty. Pass its markup as html, or the path of an .html file.")
    if len(data) > MAX_PAGE_BYTES:
        raise PageError("The page is over 2 MiB. Show less data, or shrink embedded images, and call again.")
    if not data.strip():
        raise PageError("That file is empty. Write the page first, or pass it as html.")
    if b"\x00" in data:
        raise PageError("That file is not UTF-8 HTML. Save it as UTF-8 text, or pass the page as html.")
    result = {
        "page_id": store_page(session_id, data),
        "note": "The reader sees the page here, in the chat. Do not link it. Call ShowPage again to show "
                "a revised version; earlier versions stay in the chat.",
    }
    blocked, viewport_height = page_problems(data.decode("utf-8", errors="replace"))
    if blocked:
        result["will_not_load"] = blocked[:_MAX_BLOCKED]
        if len(blocked) > _MAX_BLOCKED:
            result["will_not_load_more"] = len(blocked) - _MAX_BLOCKED
        result["fix"] = ("The page has no network or sibling files. If these matter, inline them "
                         "(CSS, JavaScript, SVG, data: images) and show the page again.")
    if viewport_height:
        result["viewport_units"] = ("The frame fits the page's content, so vh and similar units do not work "
                                    "here. Use px heights and show the page again.")
    return result

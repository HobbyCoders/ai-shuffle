"""The in-app terminal for the stock CLI's own login: ``claude auth login``.

The user signs in to Claude Code the same way they would in any terminal: the
CLI prints Anthropic's sign-in link, the user opens it, and pastes the code the
page shows back into the CLI. AI Shuffle only runs the command on a
pseudo-terminal, shows what it prints and passes typed lines to it. It never
reads, stores or forwards anything the CLI writes to its config dir.

- One login at a time per worker. Starting again while one runs returns it;
  starting one while another caller's tagged run is going is refused.
- Only ``claude auth login`` runs here; there is no general shell.
- Echo is off on a Unix terminal, so a pasted code never lands in the output
  kept in memory (a Windows console has no echo switch); typed input is
  written to the CLI and not kept or logged.
- Output lives in memory only, is cleared when a new login starts, and is
  dropped a few minutes after the command exits. An unattended login is
  stopped after 15 minutes.
- Every worker with a terminal: a Unix PTY (Docker, Linux, macOS, the desktop
  app) or a Windows ConPTY console. Another worker of the account can drive
  it too (:mod:`app.core.worker_sign_ins`).
- The login signs in to the active saved sign-in's folder
  (:mod:`app.core.claude_subscriptions`), or to a fresh folder when Settings
  adds another subscription; such a run carries a ``tag``. Only its owner can
  stop it (the untagged :meth:`LoginTerminal.cancel` refuses), while the
  terminal relay still reads it and types into it through the untagged routes.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
import time
from typing import Optional

from fluid.tools.child_env import scrub_child_env

from app.core import claude_cli_status
from app.core.cli_bridge import PtyProcess, WindowsPtyProcess, is_pty_available

logger = logging.getLogger(__name__)

LOGIN_ARGS = ("auth", "login")
MAX_INPUT_CHARS = 4096
_MAX_OUTPUT_CHARS = 64 * 1024
_IDLE_LIMIT_SECONDS = 15 * 60
_KEEP_AFTER_EXIT_SECONDS = 5 * 60

_ANSI_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"   # OSC (hyperlinks, titles)
    r"|\x1b\[[0-?]*[ -/]*[@-~]"            # CSI
    r"|\x1b[@-Z\\-_]"                      # other two-byte escapes
)
_URL_RE = re.compile(r"https://[^\s\x1b\x07<>\"']+")


def clean_terminal_text(text: str) -> str:
    """Terminal output as plain text: escapes removed, CRLF normalized."""
    text = _ANSI_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return "".join(ch for ch in text if ch in "\n\t" or ch >= " ")


def terminal_supported() -> bool:
    """Whether this worker offers the in-app login terminal: it has a PTY
    (Unix) or ConPTY (Windows 10 1809 and later)."""
    return is_pty_available()


def _login_env(home_env: Optional[dict] = None) -> dict:
    """Scrubbed env for the CLI login. ``home_env`` picks the sign-in folder;
    None is the active saved sign-in (``{}`` would be the default folder)."""
    env = {k: v for k, v in scrub_child_env().items()
           if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")}
    from app.core import claude_cli_home, claude_subscriptions

    if home_env is None:
        try:
            claude_subscriptions.apply_cli_home(env)
        except claude_subscriptions.SubscriptionError:
            # Login can repair the default folder; turns still require a match.
            claude_cli_home.bind_sign_in(env, {})
    else:
        claude_cli_home.bind_sign_in(env, home_env)
    env["TERM"] = "dumb"
    env["NO_COLOR"] = "1"
    return env


class LoginTerminal:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc: Optional[PtyProcess] = None
        self._text = ""
        self._base = 0          # absolute offset of self._text[0]
        self._url: Optional[str] = None
        self._started_at = 0.0
        self._ended_at: Optional[float] = None
        self._exit_code: Optional[int] = None
        self._error: Optional[str] = None
        self._tag: Optional[str] = None
        # Lines typed in. A console that echoes them (Windows has no echo
        # switch) must not hand the code back with the output.
        self._typed: list[str] = []

    # -- internal ---------------------------------------------------------
    def _pump(self) -> None:
        proc = self._proc
        if proc is None:
            return
        chunk = proc.take_output()
        if chunk:
            text = clean_terminal_text(chunk.decode("utf-8", errors="replace"))
            self._text += text
            for line in self._typed:
                # Same length: offsets already handed out stay valid.
                self._text = self._text.replace(line, "*" * len(line))
            if len(self._text) > _MAX_OUTPUT_CHARS:
                drop = len(self._text) - _MAX_OUTPUT_CHARS
                self._text = self._text[drop:]
                self._base += drop
            if self._url is None:
                # Search the cleaned text so a link split across reads, or
                # wrapped in a terminal hyperlink escape, is still found whole
                # once its line has ended.
                for line in self._text.split("\n")[:-1]:
                    match = _URL_RE.search(line)
                    if match:
                        self._url = match.group(0).rstrip(".,;)")
                        break
        if not proc.running and self._ended_at is None:
            proc.wait(1)
            self._exit_code = proc.exit_code
            self._ended_at = time.monotonic()
            from app.core import claude_subscriptions

            claude_subscriptions.invalidate_identity()
            claude_cli_status.invalidate()
        elif proc.running and time.monotonic() - self._started_at > _IDLE_LIMIT_SECONDS:
            proc.terminate()
            self._error = "The sign-in was stopped after 15 minutes. Start it again when you are ready."

    def _expire(self) -> None:
        if (self._ended_at is not None
                and time.monotonic() - self._ended_at > _KEEP_AFTER_EXIT_SECONDS):
            self._reset()

    def _reset(self) -> None:
        self._proc = None
        self._text, self._base, self._url = "", 0, None
        self._ended_at = self._exit_code = self._error = None
        self._tag = None
        self._typed = []

    def _state(self, offset: int = 0) -> dict:
        proc = self._proc
        start = max(0, offset - self._base)
        return {
            "supported": terminal_supported(),
            "active": proc is not None,
            "running": bool(proc and proc.running),
            "exit_code": self._exit_code,
            "succeeded": self._exit_code == 0 if self._ended_at is not None else None,
            "output": self._text[start:],
            "offset": self._base + len(self._text),
            "reset": offset < self._base or offset > self._base + len(self._text),
            "url": self._url,
            "error": self._error,
        }

    # -- public -----------------------------------------------------------
    def start(self, binary: Optional[str] = None, *, home_env: Optional[dict] = None,
              tag: Optional[str] = None) -> dict:
        with self._lock:
            self._pump()
            if self._proc is not None and self._proc.running:
                if self._tag != tag:
                    raise RuntimeError("Another Claude sign-in is already running. "
                                       "Finish or cancel it first.")
                return self._state()
            if not terminal_supported():
                raise RuntimeError("Sign in from your own terminal on this machine: run `claude auth login`.")
            if binary is None:
                binary = claude_cli_status.get_status(force=True).binary_path
                if not binary:
                    from fluid.engine.delegated import ClaudeCliMissingError
                    raise ClaudeCliMissingError()
            self._reset()
            cwd = os.environ.get("USERPROFILE" if sys.platform == "win32" else "HOME") or None
            terminal = WindowsPtyProcess if sys.platform == "win32" else PtyProcess
            self._proc = terminal([binary, *LOGIN_ARGS], env=_login_env(home_env), cwd=cwd, echo=False)
            self._tag = tag
            self._started_at = time.monotonic()
            logger.info("Started `claude auth login` in the in-app terminal")
            return self._state()

    def _refuse_tagged(self) -> None:
        if self._tag is not None and self._proc is not None:
            raise RuntimeError("This worker's sign-in was started from Settings > Providers > "
                               "Another Subscription there. Finish or cancel it on that worker.")

    def read(self, offset: int = 0, *, untagged: bool = False) -> dict:
        """``untagged``: refuse a tagged (add-another) run instead of showing it."""
        with self._lock:
            self._pump()
            self._expire()
            if untagged:
                self._refuse_tagged()
            return self._state(offset)

    def send(self, text: str, offset: int = 0, *, untagged: bool = False) -> dict:
        if not isinstance(text, str) or len(text) > MAX_INPUT_CHARS:
            raise ValueError("Input is too long.")
        line = text.replace("\r", "").replace("\n", "")
        with self._lock:
            self._pump()
            if untagged:
                self._refuse_tagged()
            if self._proc is None or not self._proc.running:
                raise RuntimeError("The sign-in is not running.")
            if len(line.strip()) >= 6:
                self._typed.append(line.strip())
            self._proc.write(line + "\r")
            self._started_at = time.monotonic()
            return self._state(offset)

    def read_for(self, tag: str) -> Optional[dict]:
        """The run's state when it belongs to ``tag``, else None."""
        with self._lock:
            self._pump()
            self._expire()
            if self._proc is None or self._tag != tag:
                return None
            return self._state()

    def cancel_for(self, tag: str) -> None:
        """Stop the run only when it belongs to ``tag``."""
        with self._lock:
            if self._tag == tag:
                self._stop()

    def cancel(self) -> dict:
        """Stop an untagged run. A running tagged run is refused: stopping it
        here would leave its owner's pending sign-in waiting on nothing."""
        with self._lock:
            if self._tag is not None and self._proc is not None and self._proc.running:
                raise RuntimeError("This sign-in was started from Settings > Providers > "
                                   "Another Subscription. Cancel it there.")
            return self._stop()

    def _stop(self) -> dict:
        with self._lock:
            proc = self._proc
            if proc is not None and proc.running:
                proc.terminate()
            self._pump()
            self._reset()
            claude_cli_status.invalidate()
            return self._state()


login_terminal = LoginTerminal()

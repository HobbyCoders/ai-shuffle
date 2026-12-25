"""Local-only Live controls. Only the Tk thread owns widgets and the Windows hotkey.

Each Bar is one lifetime. The coordinator owns authorization, observation and
input; this module can only select an app, return focus and emit local intents.
"""

from __future__ import annotations

import ctypes
import sys
import threading
from collections.abc import Callable
from copy import deepcopy
from ctypes import wintypes as wt

from . import safety, scaling, windows
from .errors import ActionError

SHORTCUT = "Ctrl+Alt+Space"
_OWNER = threading.Lock()  # serialize hotkey release and immediate reopen
_BG, _CARD, _INK, _DIM = "#131720", "#232b39", "#f3f6fa", "#b8c5db"
_ACCENT, _WARN, _KEY = "#76ead2", "#ffcb85", "#010102"
_FONT = ("Segoe UI", 10)
_BOLD = (*_FONT, "bold")


class Bar:
    """Start off the event loop; render and close never wait for Tk."""

    def __init__(self, emit: Callable[[str, dict], None]) -> None:
        self._emit = emit
        self._lock = threading.Lock()
        self._latest: dict = {}
        self._closed = threading.Event()
        self._ready = threading.Event()
        self._started = False
        self._error = ""

    def start(self) -> None:
        """Wait for protected windows and a registered shortcut, or raise ValueError."""
        with self._lock:
            if self._closed.is_set():
                raise ValueError("This Live bar has closed.")
            if not self._started:
                self._started = True
                threading.Thread(target=self._run, name="live-bar", daemon=True).start()
        if not self._ready.wait(6):
            self.close()
            raise ValueError("The Live bar did not start in time.")
        if self._error or self._closed.is_set():
            raise ValueError(self._error or "This Live bar has closed.")

    def render(self, state: dict) -> None:
        """Publish a snapshot, superseding any unpainted frame."""
        with self._lock:
            if not self._closed.is_set():
                self._latest = deepcopy(state)

    def close(self) -> None:
        """Request teardown on the owner thread, including during startup."""
        self._closed.set()

    def _snapshot(self) -> dict:
        with self._lock:
            return self._latest

    def _run(self) -> None:
        try:
            if not _OWNER.acquire(timeout=2):
                raise ValueError("Another Live bar still owns the desktop shortcut.")
            try:
                if not self._closed.is_set():
                    _run_tk(self)
            finally:
                _OWNER.release()
        except ValueError as exc:
            self._error = str(exc)
        except Exception as exc:  # noqa: BLE001 - translate GUI thread failures for start()
            self._error = (
                f"Could not open Live ({type(exc).__name__}). Check Tk and desktop access."
            )
        finally:
            notify = self._ready.is_set() and not self._closed.is_set()
            self.close()
            self._ready.set()
            if notify:  # Unexpected teardown must end the session, not leave it headless.
                self._emit("close", {})


class _Native:
    """Per-bar DLL signatures; no changes to the process-wide ctypes wrappers."""

    pending: int | None = None

    def __init__(self, root, overlay) -> None:
        u = self.user = ctypes.WinDLL("user32")
        u.GetParent.argtypes, u.GetParent.restype = [wt.HWND], wt.HWND
        u.GetWindowLongW.argtypes = [wt.HWND, wt.INT]
        u.SetWindowLongW.argtypes = [wt.HWND, wt.INT, wt.LONG]
        u.SetWindowDisplayAffinity.argtypes = [wt.HWND, wt.DWORD]
        u.SetWindowPos.argtypes = [wt.HWND, wt.HWND, *([wt.INT] * 4), wt.UINT]
        u.SetForegroundWindow.argtypes = [wt.HWND]
        u.RegisterHotKey.argtypes = [wt.HWND, wt.INT, wt.UINT, wt.UINT]
        u.UnregisterHotKey.argtypes = [wt.HWND, wt.INT]
        self.bar = self._protect(root, False)
        self.overlay = self._protect(overlay, True)

    def _protect(self, window, click_through: bool) -> int:
        # Work on Tk's top-level wrapper, not its client child. Neither window
        # takes focus on show/click: activate only on deliberate text entry.
        u = self.user
        hwnd = u.GetParent(window.winfo_id())
        flags = 0x08000000 | 0x80  # WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        if click_through:
            flags |= 0x80000 | 0x20  # WS_EX_LAYERED | WS_EX_TRANSPARENT
        if not hwnd:
            raise ValueError("Windows could not create the Live overlay.")
        u.SetWindowLongW(hwnd, -20, u.GetWindowLongW(hwnd, -20) | flags)
        if u.GetWindowLongW(hwnd, -20) & flags != flags:
            raise ValueError("Windows could not protect the Live overlay from input.")
        if not u.SetWindowDisplayAffinity(hwnd, 0x11):  # WDA_EXCLUDEFROMCAPTURE
            raise ValueError("Windows could not exclude Live from screen capture.")
        return hwnd

    def register(self) -> None:
        # Tk's own message pump consumes thread messages. Route WM_HOTKEY to
        # the wrapper HWND and snapshot foreground *before* entering Tk again.
        com = self.com = ctypes.WinDLL("comctl32")
        args = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        proc = ctypes.WINFUNCTYPE(wt.LPARAM, *args, wt.WPARAM, wt.WPARAM)
        com.DefSubclassProc.argtypes, com.DefSubclassProc.restype = args, wt.LPARAM
        com.SetWindowSubclass.argtypes = [wt.HWND, proc, wt.WPARAM, wt.WPARAM]
        com.RemoveWindowSubclass.argtypes = [wt.HWND, proc, wt.WPARAM]

        @proc
        def dispatch(hwnd, msg, wp, lp, subclass, data):
            if msg == 0x0312 and wp == 1:  # WM_HOTKEY
                self.pending = windows.foreground_window() or 0
                return 0
            return com.DefSubclassProc(hwnd, msg, wp, lp)

        self.proc = dispatch  # hold until after HWND destruction
        if not com.SetWindowSubclass(self.bar, dispatch, 1, 0):
            raise ValueError("Live could not listen for its keyboard shortcut.")
        if not self.user.RegisterHotKey(self.bar, 1, 0x4003, 0x20):  # NOREPEAT | CTRL | ALT
            com.RemoveWindowSubclass(self.bar, dispatch, 1)
            raise ValueError(f"{SHORTCUT} is unavailable. Release that shortcut and retry.")

    def release(self) -> None:
        self.user.UnregisterHotKey(self.bar, 1)
        self.com.RemoveWindowSubclass(self.bar, self.proc, 1)

    def place(self, hwnd: int, x: int, y: int, width: int, height: int) -> None:
        # Unlike Tk geometry strings, Win32 handles signed monitor coordinates.
        if not self.user.SetWindowPos(hwnd, -1, x, y, width, height, 0x10):  # NOACTIVATE
            raise ValueError("Windows could not position Live.")

    def restore(self, pinned: windows.WindowInfo) -> bool:
        foreground = windows.foreground_window()
        if foreground == self.bar:
            try:
                current = windows.find_window(pinned.id, [])
            except ActionError:
                return False
            if current.pid != pinned.pid or not current.bounds:
                return False
            if windows.foreground_window() == self.bar:
                self.user.SetForegroundWindow(pinned.id)
        return windows.foreground_window() == pinned.id


def _run_tk(bar: Bar) -> None:
    if sys.platform != "win32" or sys.getwindowsversion().build < 19041:
        raise ValueError("Live requires Windows 10 version 2004 or newer for capture exclusion.")
    import tkinter as tk

    scaling._ensure_dpi_awareness()
    root = tk.Tk()
    try:
        overlay = tk.Toplevel(root, bg=_KEY)
        overlay.attributes("-transparentcolor", _KEY)
        for window in (root, overlay):
            window.overrideredirect(True)
            window.attributes("-topmost", True)
            window.geometry("1x1+0+0")
        root.update_idletasks()  # create both wrappers before showing any content
        native = _Native(root, overlay)
        ui = _Panel(bar, native)
        ui.build(tk, root, overlay)
        native.register()
        try:
            # A Tk callback error must fail closed; Tk normally prints it and continues.
            root.report_callback_exception = lambda *_: root.quit()
            ui.tick()
            if not bar._closed.is_set():
                bar._ready.set()
                root.mainloop()
        finally:
            native.release()
    finally:
        root.destroy()
        # Do not leave a Tk interpreter in a Python reference cycle: collection
        # on another thread can terminate the process in Tcl_AsyncDelete.
        root.__dict__.pop("report_callback_exception", None)


def _one_line(text: str, limit: int) -> str:
    compact = " ".join(text.split())
    return compact if len(compact) <= limit else compact[: limit - 1] + "…"


def _consent(state: dict) -> str:
    if state["model"] == "Local controls":
        processing = (
            "Use exact control names only, for example “Show me Square root”. "
            "Nothing is uploaded to a model."
        )
        verification = "checks the result locally."
    else:
        processing = (
            f"On each request, ChatGPT ({state['model']}) receives the visible window and "
            "its controls."
        )
        verification = "sends the window to ChatGPT again afterward to check the result."
    return (
        f"Focus an app and press {SHORTCUT} to share that window.\n"
        f"{processing} Admin devices can send typed or voice requests. Prompts and "
        f"answers are shared with the opening admin ({state['source']}). "
        f"Guide only points. Assist asks before each input and {verification}"
    )


class _Panel:
    """Tk thread only. Keep the entry alive across remote state changes."""

    def __init__(self, bar: Bar, native: _Native) -> None:
        self.bar = bar
        self.native = native
        self.state: dict | None = None
        self.pinned: windows.WindowInfo | None = None
        self.editing = False
        self.consumed = None
        self.mode = "guide"
        self.mark = None

    def build(self, tk, root, overlay) -> None:
        self.tk, self.root = tk, root
        self.canvas = tk.Canvas(overlay, bg=_KEY, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        root.title("AI Shuffle Live")
        root.configure(bg=_BG, highlightbackground="#394459", highlightthickness=1)
        root.protocol("WM_DELETE_WINDOW", self._close)
        root.bind("<Escape>", lambda _: self._stop())
        self.width = min(root.winfo_screenwidth() - 24, round(root.winfo_fpixels("420p")))
        self.x, self.y = (root.winfo_screenwidth() - self.width) // 2, 32
        header = tk.Frame(root, bg=_BG)
        header.pack(fill="x", padx=12, pady=10)
        logo = tk.Label(header, text="●  AI Shuffle Live", fg=_ACCENT, bg=_BG, font=_BOLD)
        logo.pack(side="left")
        self._button(header, "Close", self._close).pack(side="right")
        self._button(header, "Stop", self._stop, "#ffabac").pack(side="right", padx=6)
        self._button(header, "Clear", self._clear).pack(side="right")
        self.status = tk.Label(header, bg=_BG, fg=_INK, font=_BOLD, anchor="w")
        self.status.pack(side="left", fill="x", expand=True, padx=10)
        for widget in (header, logo, self.status):
            widget.configure(cursor="fleur")
            widget.bind("<ButtonPress-1>", self._grab)
            widget.bind("<B1-Motion>", self._move)
        self.context = tk.Label(root, bg=_BG, fg=_DIM, font=_FONT, anchor="w")
        self.context.pack(fill="x", padx=12)
        self.body = tk.Frame(root, bg=_BG)
        self.body.pack(fill="x", padx=12, pady=8)
        self.hint = tk.Label(
            root,
            bg=_BG,
            fg=_WARN,
            font=_FONT,
            anchor="w",
            justify="left",
            wraplength=self.width - 36,
        )
        self.hint.pack(fill="x", padx=12, pady=(0, 6))
        self.compose = tk.Frame(root, bg=_CARD, padx=6, pady=6)
        self.toggle = self._button(self.compose, "Guide", self._mode, _ACCENT)
        self.toggle.pack(side="left")
        self._button(self.compose, "Send", self._ask, _ACCENT).pack(side="right")
        self.entry = tk.Entry(
            self.compose,
            bg=_CARD,
            fg=_INK,
            font=("Segoe UI", 11),
            relief="flat",
            insertbackground=_ACCENT,
            selectbackground="#395978",
            width=1,
        )
        self.entry.pack(fill="x", expand=True, padx=10, pady=4)
        self.entry.bind("<ButtonPress-1>", lambda _: self._focus())
        self.entry.bind("<FocusIn>", lambda _: self._begin_edit())
        self.entry.bind("<FocusOut>", self._end_edit)
        self.entry.bind("<Return>", lambda _: self._ask())

    def _button(self, parent, text, command, color=_INK):
        btn = self.tk.Button(
            parent,
            text=text,
            command=command,
            font=_BOLD,
            takefocus=False,
            cursor="hand2",
            bg=_CARD,
            fg=color,
            activebackground="#394459",
            activeforeground=color,
            relief="flat",
            bd=0,
            padx=9,
            pady=4,
        )
        btn.bind("<Key>", lambda _: "break")
        return btn

    def _grab(self, event) -> None:
        self.offset = event.x_root - self.x, event.y_root - self.y

    def _move(self, event) -> None:
        self.x, self.y = event.x_root - self.offset[0], event.y_root - self.offset[1]
        self._position()

    def _position(self) -> None:
        self.native.place(self.native.bar, self.x, self.y, self.width, self.root.winfo_reqheight())

    def _plain(self, text: str, approval: bool = False) -> None:
        # Text is data, never markup. Keep even a long literal or multiline value
        # fully available, without pushing the decision buttons off the screen.
        tk = self.tk
        frame = tk.Frame(self.body, bg=_CARD)
        frame.pack(fill="x", pady=(4, 0))
        box = tk.Text(
            frame,
            wrap="char" if approval else "word",
            height=1,
            width=1,
            bd=0,
            highlightthickness=0,
            padx=9,
            pady=7,
            bg=_CARD,
            fg=_INK,
            font=("Consolas", 10) if approval else _FONT,
        )
        scroll = tk.Scrollbar(frame, command=box.yview)
        box.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        box.pack(fill="both", expand=True)
        box.insert("1.0", text)
        box.configure(state="disabled")
        self.root.update_idletasks()
        self._position()
        self.root.update_idletasks()
        lines = (box.count("1.0", "end", "displaylines") or (1,))[0]
        limit = 10 if approval else 6
        if lines <= limit:
            scroll.pack_forget()
        box.configure(height=max(1, min(limit, lines)))

    def _paint(self, state: dict) -> None:
        tk = self.tk
        phase = state.get("phase", "starting")
        picking = phase == "pick"
        self.status.config(
            text={"pick": "Choose a window", "approval": "Confirm input"}.get(
                phase, phase.capitalize()
            )
        )
        for child in self.body.winfo_children():
            child.destroy()
        self.context.config(text="")
        self.hint.config(text="")
        if picking or not self.pinned:
            self.pinned = None
            self.editing = False
            self.entry.delete(0, "end")
            self.compose.pack_forget()
            self.mode = state.get("mode", "guide")
            self.toggle.config(text=self.mode.capitalize())
            if picking:
                tk.Label(
                    self.body,
                    text=_consent(state),
                    font=_FONT,
                    justify="left",
                    anchor="w",
                    wraplength=self.width - 36,
                    bg=_BG,
                    fg=_INK,
                ).pack(fill="x")
                self.hint.config(text=state.get("message") or "Stop ends sharing  ·  Close exits Live")
        else:
            source, mode = state["source"], state["mode"].capitalize()
            self.context.config(
                text=f"{source}   /   {mode}   /   {_one_line(state['target'], 42)}"
            )
            stop = "Esc to stop sharing" if safety.escape_available() else "Stop ends sharing"
            self.hint.config(text=f"{SHORTCUT} to type or return   ·   {stop}")
            self.compose.pack(fill="x", padx=12, pady=(0, 12))
        if phase == "approval" and self.pinned and state["mode"] == "assist" and state["approval"]:
            # Never mix instructions from the model into the trusted action box.
            tk.Label(
                self.body, text="Allow this one input?", anchor="w", bg=_BG, fg=_WARN, font=_BOLD
            ).pack(fill="x")
            self._plain(state["approval"], approval=True)
            row = tk.Frame(self.body, bg=_BG)
            row.pack(fill="x", pady=(8, 0))
            for name, title, color in (
                ("decline", "Decline", _INK),
                ("approve", "Allow once", _WARN),
            ):
                button = self._button(row, title, lambda n=name: self._decide(state, n), color)
                button.pack(side="left", padx=(0, 6))
        elif state.get("message"):
            self._plain(state["message"])  # never used for approval text
        self.root.update_idletasks()
        self._position()
        self.root.update_idletasks()

    def tick(self) -> None:
        if self.bar._closed.is_set():
            self.root.quit()
            return
        state = self.bar._snapshot()
        pressed, self.native.pending = self.native.pending, None
        if state is not self.state:
            self._paint(state)
            self.state = state
            self.native.pending = None  # never accept a key queued before consent was painted
        elif pressed is not None:
            self._shortcut(pressed)
        mark = state.get("mark")
        if mark and (
            not self.pinned or self.editing or windows.foreground_window() != self.pinned.id
        ):
            mark = None
        if mark != self.mark:
            self.mark = mark
            self.canvas.delete("all")
            bounds = _draw(self.canvas, mark) if mark else (0, 0, 1, 1)
            self.native.place(self.native.overlay, *bounds)
        self.root.after(24, self.tick)

    def _emit(self, name: str, **payload) -> None:
        if not self.bar._closed.is_set():
            self.bar._emit(name, payload)

    def _close(self) -> None:
        self._emit("close")
        self.bar.close()

    def _stop(self) -> None:
        self.pinned = None
        self.entry.delete(0, "end")
        self._emit("stop")

    def _clear(self) -> None:
        self.entry.delete(0, "end")
        if self.state.get("phase") == "approval":
            self.consumed = self.state["revision"]
        self._emit("clear")

    def _mode(self) -> None:
        self.mode = "assist" if self.mode == "guide" else "guide"
        self.toggle.config(text=self.mode.capitalize())

    def _shortcut(self, foreground: int) -> None:
        if self.state.get("phase") == "pick":
            if self.pinned or not self.root.winfo_viewable():
                return
            try:
                win = windows.find_window(foreground, scaling.enumerate_displays())
            except ActionError:
                self.hint.config(text="Choose a visible app window, then try again.")
                return
            if not win.foreground or windows.foreground_window() != foreground:
                self.hint.config(text="Focus changed. Press the shortcut again to share.")
                return
            if self.state is self.bar._snapshot():
                self.pinned = win
                self._emit("pick", window=win, revision=self.state["revision"])
        elif self.pinned:
            if foreground == self.native.bar and self.editing:
                self.native.restore(self.pinned)
            else:
                self._focus()

    def _focus(self) -> None:
        if self.pinned and not self.bar._closed.is_set():
            self.native.user.SetForegroundWindow(self.native.bar)
            if windows.foreground_window() == self.native.bar:
                self.entry.focus_force()
                self._begin_edit()
            else:
                self.hint.config(text="Windows kept the app in front. Click the input to type.")

    def _end_edit(self, event) -> None:
        self.editing = False

    def _begin_edit(self) -> None:
        if self.pinned and not self.editing:
            self.editing = True
            if self.state["phase"] == "approval":
                self.consumed = self.state["revision"]
            self._emit("editing")

    def _ask(self) -> None:
        prompt = self.entry.get().strip()
        if (
            not prompt
            or not self.pinned
            or self.bar._closed.is_set()
            or self.bar._snapshot().get("phase") == "pick"
        ):
            return
        if len(prompt) > 1500:
            self.hint.config(text="Use up to 1,500 characters per request.")
            return
        if not self.native.restore(self.pinned):
            self.hint.config(text="Return to the shared window and try again.")
            return
        self.entry.delete(0, "end")
        self.editing = False
        self._emit("ask", prompt=prompt, mode=self.mode)

    def _decide(self, state: dict, name: str) -> None:
        if (
            not self.pinned
            or self.editing
            or state is not self.bar._snapshot()
            or state["phase"] != "approval"
            or state["mode"] != "assist"
            or not state["approval"]
            or self.bar._closed.is_set()
            or self.consumed == state["revision"]
        ):
            return
        if not self.native.restore(self.pinned) and name == "approve":
            self.hint.config(text="Focus the shared window before allowing input.")
            return
        if state is self.bar._snapshot():
            self.consumed = state["revision"]
            self._emit(name, revision=self.consumed)


def _draw(canvas, mark: dict) -> tuple[int, int, int, int]:
    """Draw in a transparent, tight local viewport around the physical target."""
    x, y, width, height = mark["rect"]
    kind = mark["kind"]
    pad = 64
    cx, cy = pad + width // 2, pad + height // 2
    for stroke, color in ((7, _BG), (3, _ACCENT)):
        if kind == "arrow":
            canvas.create_line(
                cx + 48,
                cy - 48,
                cx,
                cy,
                width=stroke,
                fill=color,
                arrow="last",
                arrowshape=(16, 20, 8),
            )
        elif kind == "point":
            canvas.create_oval(cx - 12, cy - 12, cx + 12, cy + 12, outline=color, width=stroke)
            canvas.create_oval(cx - 3, cy - 3, cx + 3, cy + 3, fill=color, outline=color)
        else:
            shape = canvas.create_oval if kind == "circle" else canvas.create_rectangle
            shape(pad - 4, pad - 4, pad + width + 4, pad + height + 4, outline=color, width=stroke)
    if label := _one_line(mark["label"], 34):
        item = canvas.create_text(cx, pad + height + 32, text=label, font=_BOLD, fill=_INK)
        left, top, right, bottom = canvas.bbox(item)
        bg = canvas.create_rectangle(
            left - 8, top - 4, right + 8, bottom + 4, fill=_BG, outline=_ACCENT
        )
        canvas.tag_lower(bg, item)
    left, top, right, bottom = canvas.bbox("all")
    canvas.move("all", -left, -top)
    return x - pad + left, y - pad + top, right - left, bottom - top

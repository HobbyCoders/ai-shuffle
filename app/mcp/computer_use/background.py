"""Windows-only routing primitives. A failed send is never a reason to send again."""
from __future__ import annotations

import time

from app.mcp.computer_use import safety, uia, windows
from app.mcp.computer_use.errors import ActionError

# A pause longer than the slow gestures in the runner probe, but stop waiting
# after the existing takeover cooldown rather than queue behind the user.
QUIET = 1.0
WAIT = 3.0


def changed():
    return ActionError("TARGET_CHANGED", "Window or input target changed. Observe again.")


def chromium(cls):
    return cls.casefold().startswith("chrome_")


def shell(cls):
    return cls in ("Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW")


def unsafe_patterns(cls):
    return cls.startswith("Tk") or cls == "#32768" or shell(cls)


def pattern(cls, el, mode="auto"):
    if unsafe_patterns(cls) or el.control_type in ("MenuItem", "MenuBar", "Menu"):
        return None
    route = uia.choose_route(el, mode)
    return None if route == "mouse" else route


def hit(backend, hwnd, point, check, axis=None):
    """Find the innermost cached control. ElementFromPoint sees the cover."""
    def lookup(provider):
        root = provider.auto.ElementFromHandle(hwnd)
        nodes = root.FindAllBuildCache(4, provider.auto.CreateTrueCondition(), provider.cache)
        best = None
        for i in range(min(nodes.Length, 2000)):
            node = nodes.GetElement(i)
            rect = node.GetCachedPropertyValue(30001)
            if not rect or len(rect) != 4:
                continue
            x, y, w, h = rect
            if x <= point[0] < x + w and y <= point[1] < y + h:
                el = provider._element(node, True)
                if el.offscreen or not el.runtime_id:
                    continue
                if axis is not None and (not el.scroll or el.scroll[axis] < 0):
                    continue
                if best is None or w * h <= best[0]:
                    best = (w * h, el)
        return best[1] if best else None

    try:
        return backend.call(lookup, check)
    except ActionError as exc:
        if exc.code != "UNSUPPORTED_CAPABILITY":
            raise
    except safety.abort.Aborted:
        raise
    except Exception:
        # Some windows cannot expose a tree. This lookup never sends input.
        return None


def reread(provider, hwnd, result):
    found = provider.find(hwnd, result.element.runtime_id)
    if found and uia.same_target(result.element, found[0]):
        return uia.ActResult(result.route, result.element, found[0])


def confirm(result, value):
    """None means the operation has no readable property; compare pixels."""
    old, new = result.element, result.after
    if result.route == "set_value" and not old.password:
        return bool(new and not new.password and new.value == value and len(value) < uia.TEXT_CHARS)
    if result.route == "toggle":
        return bool(new and old.toggle_state and new.toggle_state and new.toggle_state != old.toggle_state)
    if result.route == "select":
        return bool(new and new.selected)
    if result.route == "scroll":
        axis = int(value[0] == 2)
        return bool(new and new.scroll and new.scroll[axis] != old.scroll[axis])
    if result.route in ("expand", "collapse"):
        return bool(new and ("collapse" if result.route == "expand" else "expand") in new.actions)
    return None


def message_allowed(cls, child, action):
    if unsafe_patterns(cls) or chromium(cls) or cls.startswith("HwndWrapper"):
        return False
    forms = child.startswith("WindowsForms10.")
    name = child.split(".")[1] if forms else child
    name = name.casefold()
    if action == "type":
        return name in {"edit", "richedit20w", "richedit50w"}
    if action == "left_click_drag":
        return not forms and name in {"static", "canvas"}
    if action == "left_click" and forms and name == "button":
        return False
    return action in ("left_click", "right_click", "scroll") and name in {
        "button", "edit", "static", "canvas", "listbox", "syslistview32", "systreeview32",
        "richedit20w", "richedit50w", *({"window"} if forms else set())}


def client(hwnd, point):
    c, w, u = windows._api()[:3]
    p = w.POINT(*point)
    if not u.ScreenToClient(hwnd, c.byref(p)):
        raise changed()
    return p


def child_at(hwnd, point):
    u = windows._api()[2]
    for _ in range(24):
        child = u.ChildWindowFromPointEx(hwnd, client(hwnd, point), 7)
        if not child or child == hwnd:
            return hwnd
        hwnd = child
    raise changed()


def focused_child(hwnd):
    c, w, u = windows._api()[:3]

    class Info(c.Structure):
        _fields_ = [("size", w.DWORD), ("flags", w.DWORD), ("active", w.HWND),
                    ("focus", w.HWND), ("others", w.HWND * 4), ("caret", w.RECT)]

    info = Info()
    info.size = c.sizeof(info)
    thread = u.GetWindowThreadProcessId(hwnd, None)
    if thread and u.GetGUIThreadInfo(thread, c.byref(info)):
        return info.focus


def packed(x, y):
    return (x & 65535) | ((y & 65535) << 16)


def message(win, cls, action, p, point, end, inputs, validate):
    if action not in ("left_click", "right_click", "scroll", "type", "left_click_drag"):
        return False
    if chromium(cls) or unsafe_patterns(cls) or p.get("path") or p.get("button", "left") != "left":
        return False
    typing = action == "type"
    text = str(p.get("text") or "")
    if typing and (not text.isprintable() or not text or p.get("paced")):
        return False
    child = focused_child(win.id) if typing else child_at(win.id, point)
    if not child or child == win.id:
        return False
    target = windows.class_name(child)
    if not message_allowed(cls, target, action):
        return False
    u = windows._api()[2]
    if end and child_at(win.id, end) != child:
        return False

    def post(msg, wp, lp):
        validate()
        if (windows.owner_pid(child) != win.pid or u.GetAncestor(child, 2) != win.id
                or windows.class_name(child) != target or (typing and focused_child(win.id) != child)):
            raise changed()
        if not inputs.call(u.PostMessageW, child, msg, wp, lp):
            raise ActionError("ACTION_FAILED", "Window rejected a posted message.", outcome="unknown")

    def coords(pt):
        where = client(child, pt)
        return packed(where.x, where.y)

    if typing:
        data = text.encode("utf-16-le")
        for i in range(0, len(data), 2):
            post(0x102, int.from_bytes(data[i:i+2], "little"), 1)
    elif action == "scroll":
        direction = p.get("scroll_direction", "down")
        delta = 120 if direction in ("up", "right") else -120
        for _ in range(int(p.get("scroll_amount", 3))):
            post(0x20A if direction in ("up", "down") else 0x20E, packed(0, delta), packed(*point))
    else:
        right = action == "right_click"
        last = coords(point)
        post(0x204 if right else 0x201, 2 if right else 1, last)
        try:
            if end:
                for step in range(1, 13):
                    inputs.sleep(float(p.get("duration", .3)) / 12)
                    last = coords(tuple(round(a + (b - a) * step / 12) for a, b in zip(point, end)))
                    post(0x200, 1, last)
        finally:
            post(0x205 if right else 0x202, 0, last)
    return True


class Borrow:
    """One foreground interval per serialized call (including a whole batch)."""
    def __init__(self, inputs, status):
        self.inputs = inputs
        self.status = status
        self.active = False

    def begin(self):
        if self.active:
            return
        inputs = self.inputs
        until = time.monotonic() + WAIT
        while True:
            inputs.check()
            stamp = safety._physical
            if not safety.hooks_ready():
                raise ActionError("USER_BUSY", "Input hooks stopped. No real input sent.")
            if time.monotonic() - stamp >= QUIET:
                break
            if time.monotonic() >= until:
                raise ActionError("USER_BUSY", "User still active. Nothing sent for this step.")
            self.status("waiting")
            inputs.sleep(.05)
        self.pointer = inputs.mouse.position
        if self.pointer is None:
            raise ActionError("DESKTOP_LOCKED", "Pointer unavailable.")
        self.front = windows.foreground_window()
        self.pid = windows.owner_pid(self.front)
        self.active = True
        inputs.borrow_stamp = stamp
        inputs.check()
        self.status("borrowing")

    def finish(self):
        inputs = self.inputs
        inputs.before_send = None
        if not self.active:
            return
        try:
            inputs.release_all()
            inputs.sleep(.016)
            if self.front and windows.owner_pid(self.front) == self.pid:
                inputs.check()
                windows.foreground(self.front)
            if inputs.mouse.position != self.pointer:
                inputs.move(self.pointer)
        finally:
            self.active = False
            inputs.borrow_stamp = None
            self.status("working")

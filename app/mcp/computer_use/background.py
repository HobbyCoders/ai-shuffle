"""Windows-only routing primitives. A failed send is never a reason to send again."""
from __future__ import annotations

import time

from app.mcp.computer_use import activity, safety, uia, windows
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


def dialog_button(backend, win, el, inputs, validate):
    """Choose a direct BN_CLICKED before Invoke. Never send both.

    The Windows proxy uses BM_CLICK, which can activate an inactive dialog
    and change its frame without notifying the dialog of the click.
    """
    def resolve(provider):
        validate()
        found = provider.find(win.id, el.runtime_id)
        if not found or not uia.same_target(el, found[0]) or found[0].rect != el.rect:
            raise changed()
        current, handle = found
        if not current.enabled or current.offscreen:
            raise changed()
        # UIA_NativeWindowHandlePropertyId. Never infer the HWND from
        # a point, ordinal or localized button label.
        return int(handle.GetCurrentPropertyValue(30020) or 0)

    child = backend.call(resolve, inputs.check)
    if not child or windows.class_name(child) != "Button":
        return None  # not a native button: leave the provider's pattern alone
    u = windows._api()[2]
    style = u.GetWindowLongW(child, -16)  # GWL_STYLE
    if not style & 0x40000000 or style & 0xf not in (0, 1):  # WS_CHILD, push or default push
        return False
    control = u.GetDlgCtrlID(child)
    # A property page routes commands through an intermediate parent.
    # GetDlgItem alone cannot detect a duplicate if it returns us first.
    if not 0 < control < 0xffff or u.GetAncestor(child, 1) != win.id or u.GetDlgItem(win.id, control) != child:
        return False
    sibling = u.GetWindow(win.id, 5)  # GW_CHILD
    for _ in range(512):
        if not sibling:
            break
        if sibling != child and u.GetDlgCtrlID(sibling) == control:
            return False
        sibling = u.GetWindow(sibling, 2)  # GW_HWNDNEXT
    else:
        return False
    validate()
    if (u.GetAncestor(child, 1) != win.id or u.GetWindowLongW(child, -16) != style
            or u.GetDlgCtrlID(child) != control or u.GetDlgItem(win.id, control) != child
            or not u.IsWindowVisible(child) or not u.IsWindowEnabled(child) or not u.IsWindowEnabled(win.id)
            or not u.IsWindowVisible(win.id) or windows.class_name(win.id) != "#32770"
            or windows.owner_pid(win.id) != win.pid or windows.owner_pid(child) != win.pid
            or (win.owner and (not windows.owned_by(win.owner, win.id) or windows.owner_pid(win.owner) != win.pid))
            or windows.window_blocks_input(child) is True or windows.class_name(child) != "Button"):
        raise changed()
    # WM_COMMAND: the high word (BN_CLICKED) is zero. SafeInput checks
    # Stop under the dispatch lock; a rejected post is not retried.
    if not inputs.call(u.PostMessageW, win.id, 0x111, control, child):
        raise ActionError("ACTION_FAILED", "Dialog rejected the button command.")
    return True


def hit(backend, hwnd, point, check, axis=None):
    """Only use a point pattern when the actual hit or its ancestry agrees."""
    def lookup(provider):
        auto = provider.auto
        root = auto.ElementFromHandle(hwnd)
        nodes = root.FindAllBuildCache(4, auto.CreateTrueCondition(), provider.cache)
        if nodes.Length > 2000:
            return None
        hits = {}
        for i in range(nodes.Length):
            node = nodes.GetElement(i)
            rect = node.GetCachedPropertyValue(30001)
            if not rect or len(rect) != 4:
                continue
            x, y, w, h = rect
            if x <= point[0] < x + w and y <= point[1] < y + h:
                el = provider._element(node, True)
                if axis is not None and (not el.scroll or el.scroll[axis] < 0):
                    continue
                if not el.offscreen and el.runtime_id:
                    hits[el.runtime_id] = (node, el)
        if not hits:
            return None
        visible = windows.window_at(point) == hwnd
        if visible:
            # ElementFromPoint is authoritative only for an uncovered point.
            node = auto.ElementFromPoint(provider.UIA.tagPOINT(*point))
        else:
            # FindAll returns descendants in tree order. Every other matching
            # rectangle must be on this path, never an overlapping sibling.
            node = next(reversed(hits.values()))[0]
        match = None
        for _ in range(64):
            if not node:
                break
            rid = tuple(node.GetCurrentPropertyValue(30000) or ())
            candidate = hits.pop(rid, None)
            if candidate:
                el = candidate[1]
                match = match or el
            if visible and (axis is None or match):
                return match
            if not hits:
                return match
            node = auto.RawViewWalker.GetParentElement(node)
        return None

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


def reread(provider, hwnd, result, value):
    found = provider.find(hwnd, result.element.runtime_id)
    if found and uia.same_target(result.element, found[0]):
        after, handle = found
        match = uia.value_matches(provider, handle, after, value) if result.route == "set_value" else None
        return uia.ActResult(result.route, result.element, after, match)


def confirm(result, value):
    """None means the operation has no readable property; compare pixels."""
    old, new = result.element, result.after
    if new is None:
        return None  # action closed the window, or no property was readable
    if result.route == "set_value" and not old.password:
        return result.value_matches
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
    return action == "scroll" and name in {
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


def dialog_focused(hwnd, pid):
    # SetForegroundWindow can succeed before a modal loop receives focus.
    # The GUI thread may still report a control in the disabled owner.
    child = focused_child(hwnd)
    return bool(child and windows.owner_pid(child) == pid
                and (child == hwnd or windows._api()[2].GetAncestor(child, 2) == hwnd))


class EditDelivery:
    """For a real click followed by keys: only inspect the exact clicked edit."""
    def __init__(self, hwnd, runtime, child, backend):
        self.hwnd, self.runtime = hwnd, runtime
        self.child, self.backend = child, backend
        self.before = None

    def _sample(self, budget, validate, retry_selection):
        validate()
        if windows.foreground_window() != self.hwnd:
            raise changed()
        if self.child:
            if focused_child(self.hwnd) != self.child:
                return None
            if windows.owner_pid(self.child) != windows.owner_pid(self.hwnd):
                raise changed()
            # EM_GETSEL: packed selection endpoints. No text or pointers cross
            # the process boundary. Bound even a stalled edit's response.
            c, w, u = windows._api()[:3]
            sel = c.c_size_t()
            ok = u.SendMessageTimeoutW(w.HWND(self.child), 0xB0, 0, 0, 2, 10, c.byref(sel))
            if not ok and retry_selection:
                return None  # Still unknown. Recheck focus on the next sample.
            return (self.child, sel.value if ok and sel.value < 0xffffffff else None)

        def focused(provider):
            validate()
            if windows.foreground_window() != self.hwnd:
                raise changed()
            return provider.focused_value(self.runtime)
        return self.backend.call(focused, validate, budget=budget)

    def observe(self, loan, validate, *, text=None, baseline=False):
        if text is not None and self.before is None:
            return False  # No later caret position can supply a missing baseline.
        # Reserve the last 70 ms of 500 for thread scheduling and restoration.
        while (remaining := loan.deadline - time.perf_counter()) > 0:
            try:
                # Retry read-back until the deadline. Before typing reserve
                # 150 ms for packets and scheduling: focus alone permits a send.
                retry_selection = text is not None or (baseline and remaining > .15)
                sample = self._sample(remaining, validate, retry_selection)
            except ActionError as exc:
                if exc.code == "UNSUPPORTED_CAPABILITY":
                    break
                raise
            if sample is not None:
                _, value = sample
                if text is None:
                    self.before = value
                    return True
                if value is None:
                    return False
                if self.child:
                    # Wait for the caret to reach the end of the inserted text,
                    # not merely the first character of a queued packet.
                    end = (self.before & 65535) + len(text.encode("utf-16-le")) // 2
                    if value != self.before and value == packed(end, end):
                        return True
                elif value != self.before and text in value:
                    return True
            loan.inputs.sleep(min(.008, remaining))
        return False


def packed(x, y):
    return (x & 65535) | ((y & 65535) << 16)


def message(win, cls, action, p, point, inputs, validate):
    # A posted right-click can open an unfocused menu which promptly
    # disappears when the next step borrows focus to select its item.
    if action not in ("scroll", "type"):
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

    def post(msg, wp, lp):
        validate()
        if (windows.owner_pid(win.id) != win.pid or windows.owner_pid(child) != win.pid or u.GetAncestor(child, 2) != win.id
                or windows.class_name(child) != target or (typing and focused_child(win.id) != child)):
            raise changed()
        if not inputs.call(u.PostMessageW, child, msg, wp, lp):
            raise ActionError("ACTION_FAILED", "Window rejected a posted message.", outcome="unknown")

    if typing:
        for char in text:
            data = char.encode("utf-16-le")
            for i in range(0, len(data), 2):
                post(0x102, int.from_bytes(data[i:i+2], "little"), 1)
            inputs.typed += 1
    elif action == "scroll":
        direction = p.get("scroll_direction", "down")
        delta = 120 if direction in ("up", "right") else -120
        for _ in range(int(p.get("scroll_amount", 3))):
            post(0x20A if direction in ("up", "down") else 0x20E, packed(0, delta), packed(*point))
    return True


def popup_handles(hwnd):
    """Visible windows above the target on its UI thread, no titles or UIA."""
    u = windows._api()[2]
    tid = u.GetWindowThreadProcessId(hwnd, None)
    current = hwnd
    found = set()
    for _ in range(128):
        current = u.GetWindow(current, 3)  # GW_HWNDPREV
        if not current:
            break
        if (u.IsWindowVisible(current) and tid and u.GetWindowThreadProcessId(current, None) == tid
                and windows.class_name(current).startswith(("HwndWrapper", "WindowsForms10.", "#32768"))):
            found.add(current)
    return found


class Borrow:
    """One short foreground interval per focus-dependent sequence."""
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
            if (not safety.physical_held() and not safety.presentation_busy()
                    and (activity.consume_borrow(inputs.session_id, stamp)
                         or time.monotonic() - stamp >= QUIET)):
                if not safety.hooks_current(QUIET):
                    raise ActionError("USER_BUSY", "Recent input outside the hooks. No real input sent.")
                break
            if time.monotonic() >= until:
                if safety.presentation_busy():
                    raise ActionError(
                        "FULL_SCREEN_APP",
                        "A full-screen app or presentation is open on this PC. Background control never "
                        "borrows the mouse or keyboard then, so nothing was sent for this step. The user "
                        "isn't in the way: don't ask them to stop using the PC. Tell them a full-screen "
                        "app blocks it, and retry only after it is windowed or closed.")
                raise ActionError("USER_BUSY", "User still active. Nothing sent for this step.")
            self.status("waiting")
            inputs.sleep(.05)
        inputs.mouse_stamp = safety._mouse_moved
        self.pointer = inputs.mouse.position
        if self.pointer is None:
            raise ActionError("DESKTOP_LOCKED", "Pointer unavailable.")
        self.front = windows.foreground_window()
        self.pid = windows.owner_pid(self.front)
        self.target = self.owner = self.surface = self.deadline = None
        self.sequence = False
        self.popups = self.page_menu = self.popup = self.reference = None
        self.edit = None
        self.read_back = False
        # Stop releases the session's watch. Keep it alive through pointer
        # cleanup so we can distinguish Escape from a mouse takeover.
        if not safety.start_idle_watch(self):
            raise ActionError("USER_BUSY", "Input hooks stopped. No real input sent.")
        self.started = time.perf_counter()
        self.active = True
        inputs.borrow_stamp = stamp
        inputs.check()
        self.status("borrowing")

    def restore_focus(self):
        current = windows.foreground_window()
        if not self.front or current == self.front or not self.target:
            return
        hwnd, pid = self.target
        if self.pid == pid:
            return  # Already working in this app. Follow its own dialog changes.
        if current and (windows.owner_pid(current) != pid or (
                current not in (hwnd, self.owner) and not windows.owned_by(hwnd, current))):
            return  # user chose another window
        # Verify an asynchronous activation inside the original loan. A
        # launch or long gesture has its own 50 ms cleanup interval.
        now = time.perf_counter()
        deadline = self.started + (.5 if self.sequence else .15)
        if not self.active or (not self.deadline and now >= deadline):
            deadline = now + .05
        def can_retry(front):
            return (self.active and front in (hwnd, self.owner) and windows.owner_pid(front) == pid
                    and windows.owner_pid(self.front) == self.pid and self.inputs.borrow_stamp == safety._physical
                    and self.inputs.token == safety.abort.generation(self.inputs.session_id))

        if (not self.pid or windows.owner_pid(self.front) != self.pid
                or not windows.foreground(self.front, return_by=deadline, expected=current, can_retry=can_retry)):
            raise ActionError("FOCUS_BLOCKED", "Input ended but Windows could not return focus. "
                              "Tell the user and do not retry the action.", outcome="partial")

    def dispatched(self):
        # Launch polling isn't a borrow. Remember the old foreground, but
        # physical input after dispatch must no longer interrupt this call.
        safety.stop_idle_watch(self)
        self.inputs.borrow_stamp = None
        self.edit = self.reference = self.page_menu = None  # no retained field, frame or callback
        self.active = False
        self.status("working")

    def check_deadline(self):
        if self.deadline and time.perf_counter() >= self.deadline:
            warning = " A menu may remain open." if self.popups is not None else ""
            raise ActionError("TARGET_CHANGED", f"Input handoff expired.{warning} Observe again.")

    def continues(self, action, following):
        if (action in ("click_element", "left_click", "double_click", "right_click")
                and following in ("key", "type")):
            self.sequence = True
            self.deadline = self.started + .43
        if self.inputs.held:
            if following not in ("mouse_move", "mouse_up", "left_mouse_up", "key_up", "key_down",
                                  "mouse_down", "left_mouse_down", "key", "type", "left_click", "right_click"):
                raise ActionError("INVALID_ARGUMENT", "End held input before waiting or observing.", outcome="partial")
        elif not (self.sequence and following in ("key", "type") and action != "type"):
            return False
        return True

    def menu_open(self):
        hwnd, pid = self.target
        if windows.owner_pid(hwnd) != pid or windows.foreground_window() != hwnd:
            raise changed()
        current = popup_handles(hwnd) - self.popups
        if len(current) > 1:
            raise changed()
        if current:
            popup = current.pop()
            if (windows.owner_pid(popup) != pid or windows.window_blocks_input(popup) is True
                    or self.popup is not None and self.popup != popup):
                raise changed()
            self.popup = popup
            return True
        if self.page_menu and self.popup is None:
            return self.page_menu(max(0., self.deadline - time.perf_counter()))
        return False

    def menu_ready(self):
        while time.perf_counter() < self.deadline:
            self.inputs.check()
            if self.menu_open():
                return
            self.inputs.sleep(.005)
        raise ActionError("NOT_CONFIRMED", "Right-click sent. No navigation key sent. "
                          "A menu may open late and remain open. Observe before continuing.",
                          confirmed=False, route="borrowed", navigation_sent=False)

    def cancel_popup(self):
        # WM_CANCELMODE is addressed to the popup itself. Never inject Esc
        # into a foreground queue that could already be the user's again.
        if self.popup and self.menu_open():
            self.inputs.call(windows._api()[2].PostMessageW, self.popup, 0x1F, 0, 0)

    def wait_for_dismissal(self):
        # Enter may still be queued behind the dialog/menu's first paint.
        # Release as soon as it closes, even if the screen hasn't repainted.
        if self.popups is None and self.surface and self.surface.modal:
            self.deadline = self.started + .1
        elif self.popups is None:
            return
        try:
            while time.perf_counter() < self.deadline:
                if self.popups is not None:
                    if not self.menu_open():
                        self.read_back = True
                        break
                elif windows.foreground_window() != self.target[0]:
                    self.read_back = True
                    break
                self.inputs.sleep(.005)
        except ActionError as exc:
            if exc.code != "USER_INTERRUPTED":
                raise

    def wait_for_dialog_focus(self):
        # Don't deactivate an owner while its modal dialog is acquiring
        # keyboard focus. Leave 30 ms of the single-key budget for return.
        hwnd, pid = self.target
        while time.perf_counter() < self.started + .12 and windows.disabled(hwnd):
            front = windows.foreground_window()
            if windows.owner_pid(front) != pid:
                return
            if front != hwnd and (not windows.owned_by(hwnd, front) or dialog_focused(front, pid)):
                return
            self.inputs.sleep(.005)

    def finish(self, *, completed=False):
        inputs = self.inputs
        inputs.before_send = None
        if not self.active:
            return
        try:
            try:
                inputs.release_all()
                # A click followed by typing/menu navigation can still be
                # draining a key chord when activation changes. Give that
                # sequence two dispatch slices before returning focus.
                if not self.read_back:
                    delay = .032 if self.sequence else .016
                    if self.deadline:
                        delay = min(delay, max(0., self.deadline - time.perf_counter()))
                    inputs.sleep(delay)
                    if completed and self.surface and not self.deadline and self.pid != self.target[1]:
                        self.wait_for_dialog_focus()
            finally:
                try:
                    inputs.return_pointer(self.pointer)
                finally:
                    self.restore_focus()
        except ActionError as exc:
            # Physical input during the delivery gap takes the pointer, but
            # cannot undo a step whose final event has already been sent.
            if not completed or exc.code != "USER_INTERRUPTED":
                raise
        finally:
            import logging
            logging.getLogger(__name__).debug("Borrow interval %.1f ms", (time.perf_counter()-self.started)*1000)
            self.dispatched()

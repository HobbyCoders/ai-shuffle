"""Short-lived, screenshot-bound guidance. Never generates desktop input."""
from __future__ import annotations

import math
import time
from dataclasses import dataclass

from .errors import ActionError


def normalize(args):
    """Astra may fill every optional slot. Strip only declared no-op values."""
    args = dict(args)
    for key in ("app", "question"):
        if args.get(key) == "":
            args.pop(key)
    if args.get("state") == "active" or (args.get("question") and args.get("state") == "paused"):
        args.pop("state")
    if isinstance(args.get("mark"), dict) and args["mark"].get("kind") == "none":
        args.pop("mark")
    return args


def notice(args):
    return (args.get("actions") == [] and "app" not in args and "mark" not in args
            and ("question" in args or "state" in args))


def validate(args):
    def short(text):
        return isinstance(text, str) and bool(text.strip()) and len(text) <= 120

    queue = args.get("queued", [])
    if not isinstance(queue, list) or len(queue) > 4 or not all(map(short, queue)):
        raise ActionError("INVALID_ARGUMENT", "Queue at most four brief task descriptions.")
    if "question" in args and (not short(args["question"]) or "state" in args):
        raise ActionError("INVALID_ARGUMENT", "Ask one short question without a state.")
    if "state" in args and args["state"] not in ("paused", "done"):
        raise ActionError("INVALID_ARGUMENT", "Use paused or done, or omit state while working.")
    if ("question" in args or "state" in args) and not notice(args):
        raise ActionError("INVALID_ARGUMENT", "Questions and task status take actions=[] without app or mark.")
    if "mark" in args and (args.get("actions") != [] or "app" in args):
        raise ActionError("INVALID_ARGUMENT", "Use a mark with actions=[] and no app.")
    if "progress" in args and not isinstance(args["progress"], str):
        raise ActionError("INVALID_ARGUMENT", "Progress must be text.")

    typed = clicked = False
    for step in args["actions"]:
        action = step.get("action")
        text = str(step.get("text", "")).lower()
        if action in ("type", "set_value"):
            if clicked or (action == "type" and ("\n" in text or "\r" in text)):
                raise ActionError("INVALID_ARGUMENT", "Observe focus before typing. Send Enter separately.")
            typed = True
        elif action in ("key", "key_down", "hold_key") and typed and text.split("+")[-1].strip() in ("enter", "return", "kp_enter"):
            raise ActionError("INVALID_ARGUMENT", "Verify typed text in the next frame before submitting.")
        elif action in ("click_element", "left_click", "double_click", "right_click", "middle_click", "triple_click"):
            if typed:
                raise ActionError("INVALID_ARGUMENT", "Verify typed text in the next frame before clicking.")
            clicked = True


@dataclass(frozen=True)
class Mark:
    kind: str
    points: tuple
    display_rect: tuple
    window: int | None
    bounds: tuple | None
    expires: float

    def visible(self):
        import win32api
        from . import windows

        monitor = win32api.MonitorFromPoint(self.points[0], 0)
        left, top, width, height = self.display_rect
        rect = (left, top, left + width, top + height)
        if not monitor or tuple(win32api.GetMonitorInfo(monitor)["Monitor"]) != rect:
            return False
        if self.window:
            left, top, width, height = self.bounds
            return (windows.foreground_window() == self.window and
                    windows._frame_rect(self.window) == (left, top, left + width, top + height))
        return True


def resolve(spec, mgr):
    if not isinstance(spec, dict):
        raise ActionError("INVALID_ARGUMENT", "Expected a mark object.")
    kind = spec.get("kind")
    if kind == "clear":
        return None
    shot = spec.get("screenshot_id")
    points = spec.get("points")
    if not (isinstance(shot, str) and shot and isinstance(points, list) and (
            kind == "ring" and len(points) == 1 or kind == "arrow" and len(points) == 2 or
            kind == "stroke" and 2 <= len(points) <= 64)):
        raise ActionError("INVALID_ARGUMENT", "Use a screenshot ID and 1 ring, 2 arrow or 2–64 stroke points.")
    geometry = mgr.mapped_geometry(shot)
    coords = []
    for pair in points:
        if not (isinstance(pair, list) and len(pair) == 2 and all(
                type(n) in (float, int) and 0 <= n < limit
                for n, limit in zip(pair, (geometry["vw"], geometry["vh"])))):
            raise ActionError("INVALID_ARGUMENT", "Mark points must be [x,y] inside the current screenshot.")
        coords.append(mgr.to_physical(*pair, shot))
    return Mark(kind, tuple(coords), geometry["display_rect"], geometry["window_id"],
                geometry["window_bounds"], time.monotonic() + 6)


def render(mark, scale):
    """Paint only the affected rectangle. White halo for dark and light apps."""
    from PIL import Image, ImageDraw

    scale = min(3, max(1, scale))
    pad = round(23 * scale)
    xs, ys = zip(*mark.points)
    left, top = min(xs) - pad, min(ys) - pad
    w, h = max(xs) + pad - left, max(ys) + pad - top
    if w * h > 10_000_000:
        raise ValueError("Mark too large")
    factor = 2 if w * h < 1_000_000 else 1
    points = [((x-left)*factor, (y-top)*factor) for x, y in mark.points]
    image = Image.new("RGBA", (w*factor, h*factor))
    draw = ImageDraw.Draw(image)
    unit = scale * factor
    for width, colour in ((7, "#ffffff"), (4, "#1665f4")):
        pen = round(unit * width)
        x, y = points[-1]
        if mark.kind == "ring":
            r = round(unit * 14 + pen/2)
            draw.ellipse((x-r, y-r, x+r, y+r), outline=colour, width=pen)
        else:
            draw.line(points, fill=colour, width=pen, joint="curve")
            if mark.kind == "arrow":
                theta = math.atan2(points[0][1]-y, points[0][0]-x)
                for angle in (theta - .55, theta + .55):
                    draw.line((x, y, x+unit*16*math.cos(angle), y+unit*16*math.sin(angle)), colour, pen)
    return left, top, image.resize((w, h), Image.Resampling.LANCZOS)

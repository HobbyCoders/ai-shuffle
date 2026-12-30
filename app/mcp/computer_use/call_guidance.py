"""Short-lived, screenshot-bound guidance. Never generates desktop input."""
from __future__ import annotations

import math
import time
from dataclasses import dataclass

from .errors import ActionError

MARK_SECONDS = 6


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
    text: str = ""

    def characters(self, now):
        return min(len(self.text), 1 + int(max(0, now - (self.expires - MARK_SECONDS)) * 45))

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
            kind in ("ring", "text") and len(points) == 1 or kind in ("arrow", "oval") and len(points) == 2 or
            kind == "stroke" and 2 <= len(points) <= 64)):
        raise ActionError("INVALID_ARGUMENT", "Use a screenshot ID and 1 ring/text, 2 arrow/oval or 2–64 stroke points.")
    text = spec.get("text", "") if kind == "text" else ""
    if kind == "text" and not (isinstance(text, str) and text.strip() and len(text) <= 80 and text.isprintable()):
        raise ActionError("INVALID_ARGUMENT", "Use 1–80 printable characters for an on-screen note.")
    geometry = mgr.mapped_geometry(shot)
    coords = []
    for pair in points:
        if not (isinstance(pair, list) and len(pair) == 2 and all(
                type(n) in (float, int) and 0 <= n < limit
                for n, limit in zip(pair, (geometry["vw"], geometry["vh"])))):
            raise ActionError("INVALID_ARGUMENT", "Mark points must be [x,y] inside the current screenshot.")
        coords.append(mgr.to_physical(*pair, shot))
    if kind == "oval" and any(a == b for a, b in zip(*coords)):
        raise ActionError("INVALID_ARGUMENT", "Give opposite corners of a box around the item to circle.")
    return Mark(kind, tuple(coords), geometry["display_rect"], geometry["window_id"],
                geometry["window_bounds"], time.monotonic() + MARK_SECONDS, text.strip())


@dataclass(frozen=True)
class Pointer:
    """Visual travel only: never hover over intermediate controls or drag across apps."""

    start: tuple
    target: tuple
    started: float
    duration: float = 0
    clicked: bool = False

    @property
    def expires(self):
        return self.started + self.duration + .55

    def position(self, now):
        t = min(1, max(0, (now - self.started) / self.duration)) if self.duration else 1
        t = t * t * (3 - 2 * t)
        return tuple(round(a + (b - a) * t) for a, b in zip(self.start, self.target))


def travel(start, target):
    distance = math.dist(start, target)
    duration = min(.21, .085 + distance / 8000) if distance > 6 else 0
    return Pointer(start, target, time.monotonic(), duration)


def render_pointer(pointer, scale, now):
    """A blue locator around the real cursor tip, with a ripple on dispatch."""
    from PIL import Image, ImageDraw

    radius = round(38 * scale)
    size = radius * 2
    image = Image.new("RGBA", (size * 2, size * 2))
    draw = ImageDraw.Draw(image)
    age = max(0, now - pointer.started - pointer.duration)
    alpha = min(1, max(0, (.55 - age) / .18))

    def ring(r, opacity):
        for width, rgb in ((5, (255, 255, 255)), (2.5, (22, 101, 244))):
            pen = round(width * scale * 2)
            d = round(r * scale * 2 + pen / 2)
            draw.ellipse((size-d, size-d, size+d, size+d),
                         outline=(*rgb, round(opacity * 255)), width=pen)

    if pointer.clicked:
        progress = min(1, age / .42)
        ring(16 + 18 * progress, (1-progress) * .9)
        ring(8 + 5 * min(1, age / .15), alpha)
    else:
        ring(13, alpha)
        if now < pointer.started + pointer.duration:
            # The real cursor stays at the origin until the guarded placement.
            tip = [(size + round(x * scale * 2), size + round(y * scale * 2))
                   for x, y in ((0, 0), (5, 22), (10, 12), (21, 9))]
            draw.polygon(tip, fill="#1665f4", outline="white", width=round(3 * scale))
    x, y = pointer.position(now)
    return x-radius, y-radius, image.resize((size, size), Image.Resampling.LANCZOS)


def _render_text(mark, scale, count, colors):
    """Lay out the full note before typing, so its anchor and line breaks stay put."""
    from PIL import Image, ImageDraw, ImageFont

    def px(n):
        return round(n * scale * 2)

    try:
        font = ImageFont.truetype("segoeuisb.ttf", px(17))
    except OSError:
        font = ImageFont.load_default(size=px(17))
    left, top, width, height = mark.display_rect
    pad = px(12)
    limit = min(px(340), width * 2 - 2 * pad)
    lines = []
    rest = mark.text
    while rest:
        end = len(rest)
        while end > 1 and font.getlength(rest[:end]) > limit:
            end -= 1
        if end < len(rest):
            end = rest.rfind(" ", 0, end) + 1 or end
        lines.append(rest[:end])
        rest = rest[end:]
    w = math.ceil(max(font.getlength(line) for line in lines)) + 2 * pad
    h = px(24) * len(lines) + px(16)
    image = Image.new("RGBA", (w, h))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, w-1, h-1), px(11), fill=colors["surface"], outline=colors["accent"], width=px(2))
    for i, line in enumerate(lines):
        draw.text((pad, px(8 + 24*i)), line[:max(0, count)], font=font, fill=colors["ink"])
        count -= len(line)
    w, h = (w+1)//2, (h+1)//2
    x, y = mark.points[0]
    x = max(left, min(x, left + width - w))
    if y + h > top + height:
        y = max(top, y - h)
    return x, y, image.resize((w, h), Image.Resampling.LANCZOS)


def render(mark, scale, count=80, *, colors):
    """Paint only the affected rectangle. A note is a themed card. Other marks lie
    on the app itself, so their white halo suits dark and light apps alike."""
    from PIL import Image, ImageDraw

    scale = min(3, max(1, scale))
    if mark.kind == "text":
        return _render_text(mark, scale, count, colors)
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
        if mark.kind == "oval":
            (ax, ay), (bx, by) = points
            r = round(unit * 5 + pen / 2)
            draw.ellipse((min(ax, bx)-r, min(ay, by)-r, max(ax, bx)+r, max(ay, by)+r),
                         outline=colour, width=pen)
        elif mark.kind == "ring":
            r = round(unit * 14 + pen/2)
            draw.ellipse((x-r, y-r, x+r, y+r), outline=colour, width=pen)
        else:
            draw.line(points, fill=colour, width=pen, joint="curve")
            if mark.kind == "arrow":
                theta = math.atan2(points[0][1]-y, points[0][0]-x)
                for angle in (theta - .55, theta + .55):
                    draw.line((x, y, x+unit*16*math.cos(angle), y+unit*16*math.sin(angle)), colour, pen)
    return left, top, image.resize((w, h), Image.Resampling.LANCZOS)

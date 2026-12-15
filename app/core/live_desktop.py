"""One foreground window, one replaceable request, at most one locally approved input.

Only the native bar can supply a window or approve a plan. State transitions run
on the app loop. The desktop's own generation guard also fences worker threads
that outlive cancellation, including physical Escape during an input operation.
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sys
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.mcp.computer_use import abort, safety
from app.mcp.computer_use.scaling import computer_use_available

logger = logging.getLogger(__name__)
SHORTCUT = "Ctrl+Alt+Space"
PICK = "Focus the window, then press Ctrl+Alt+Space to share. Esc stops sharing."
IDLE_SECONDS = 300
APPROVAL_SECONDS = 45
MAX_STEPS = 6
INPUT = {"click", "set_value", "scroll"}


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    message: str = Field(min_length=1, max_length=400)
    action: Literal["answer", "point", "highlight", "circle", "arrow", "click", "set_value", "scroll"]
    element: int = Field(default=0, ge=0)
    box: list[int] = Field(default_factory=list, max_length=4)
    value: str = Field(default="", max_length=256)
    delta: int = Field(default=0, ge=-5, le=5)

    def checked(self, mode, observation):
        if self.action in INPUT and mode != "assist":
            raise ValueError("Guide cannot control the window. Ask for a highlight instead.")
        if self.action == "answer":
            return None
        if self.element:
            if self.element > len(observation.elements):
                raise ValueError("That control isn't available. Try again.")
        elif not (len(self.box) == 4 and 0 <= self.box[0] < self.box[2] <= 1000
                  and 0 <= self.box[1] < self.box[3] <= 1000):
            raise ValueError("I couldn't locate the control. Try again.")
        if self.action == "set_value" and not (
            self.element and self.value and self.value.isprintable()
            and observation.elements[self.element - 1].get("set_value") is True
        ):
            raise ValueError("Choose an editable field and a short, single line of text.")
        if self.action == "scroll" and not self.delta:
            raise ValueError("No scroll direction was given.")
        return observation.rect(self.model_dump())

    def describe(self, rect):
        x, y, width, height = rect
        where = f"at ({x + width // 2}, {y + height // 2})"
        if self.action == "set_value":
            return f"Replace field {where} with {json.dumps(self.value, ensure_ascii=False)}"
        if self.action == "scroll":
            direction = "up" if self.delta > 0 else "down"
            return f"Scroll {direction} {abs(self.delta)} notches {where}"
        return f"Click {where}"


def _desktop(session_id, target):
    from app.mcp.computer_use.live_desktop import Desktop
    return Desktop(session_id, target)


def _bar(emit):
    from app.mcp.computer_use.live_bar import Bar
    return Bar(emit)


async def _decide(**kwargs):
    from app.core.live_vision import decide
    return await decide(**kwargs)


async def _enabled():
    from app.api.computer_use import get_computer_use_enabled
    from app.db.async_database import run_sync
    return await run_sync(get_computer_use_enabled)


async def capability():
    if sys.platform != "win32":
        return "", "Choose a Windows desktop worker to use Live."
    if not await _enabled():
        return "", "Turn on Computer use on the Windows worker first."
    supported, _ = await asyncio.to_thread(computer_use_available)
    if not supported:
        return "", "Computer use isn't available on this desktop."
    from app.core import live_vision
    if not await live_vision.available():
        return LOCAL, ""
    return live_vision.default_model(), ""


LOCAL = "Local controls"


def exact_control(prompt: str, mode: str, elements: list[dict]) -> Decision | None:
    """No language model or guesswork when Windows exposes a unique, named control."""
    request = " ".join(prompt.casefold().split()).rstrip("?.!")
    for verb in ("show me", "where is", "point to", "highlight", "circle", "click"):
        if request.startswith(verb + " "):
            break
    else:
        return None
    name = request[len(verb) + 1:]
    label = name.removeprefix("the ").removesuffix(" button").strip('"“”')
    matches = [el for el in elements if el.get("name") and
               " ".join(el["name"].casefold().split()) in (name, label)]
    if len(matches) > 1:
        raise ValueError("Several controls have that name. Specify where to look.")
    if not matches:
        return None
    item = matches[0]
    action = {"circle": "circle", "point to": "point"}.get(verb, "highlight")
    if mode == "assist" and verb == "click":
        action = "click"
    return Decision(action=action, element=item["element"], message=f"{item['name'][:180]} · Windows control")


class Live:
    def __init__(self, source: str, model: str):
        self.source = source
        self.model = model
        self.session = secrets.token_hex(16)
        self.revision = 0
        self.phase = "pick"
        self.mode = "guide"
        self.message = PICK
        self.mark = None
        self.approval = ""
        self.latency_ms = None
        self.target = ""
        self.last_use = time.monotonic()
        self.history = []
        self.steps = 0
        self.prompt = ""
        self.desktop = None
        self.sid = None
        self.job = None
        self.watchdog = None
        self.events = set()
        self.bar = None
        self.closed = False
        self.lock = asyncio.Lock()

    def snapshot(self):
        return {
            "available": True, "reason": "", "active": True, "session": self.session,
            "phase": self.phase, "target": self.target, "mode": self.mode, "message": self.message,
            "revision": self.revision, "shortcut": SHORTCUT, "model": self.model, "latency_ms": self.latency_ms,
        }

    def _show(self, phase, message, *, mark=None, approval=""):
        self.phase, self.message = phase, message
        self.mark, self.approval = mark, approval
        self.revision += 1
        if not self.closed:
            self.bar.render({**self.snapshot(), "mark": mark, "approval": approval,
                             "source": "Paired worker" if self.source else "This worker"})

    async def start(self):
        loop = asyncio.get_running_loop()

        def emit(event, payload):
            if not loop.is_closed():
                loop.call_soon_threadsafe(self._schedule, event, payload)

        if not await asyncio.to_thread(safety.ensure_started):
            raise ValueError("The emergency Escape key isn't available. Live can't start.")
        self.bar = _bar(emit)
        await asyncio.to_thread(self.bar.start)
        self._show("pick", PICK)
        self.watchdog = asyncio.create_task(self._watch())

    def _schedule(self, event, payload):
        if not self.closed:
            task = asyncio.create_task(self._native(event, payload))
            self.events.add(task)
            task.add_done_callback(self.events.discard)

    async def _native(self, event, payload):
        try:
            async with self.lock:
                if self.closed:
                    return
                if event == "close":
                    await self._close()
                elif event == "stop":
                    await self._release()
                elif event == "pick" and self.phase == "pick" and payload.get("revision") == self.revision:
                    await self._pick(payload["window"])
                elif self.target:
                    if event in ("editing", "clear"):
                        await self._clear()
                    elif event == "ask":
                        await self._ask(payload["prompt"], payload["mode"])
                    elif self.phase == "approval" and payload.get("revision") == self.revision:
                        if event == "approve":
                            self.last_use = time.monotonic()
                            self._show("acting", "Applying the approved step…")
                            self.confirm.set()
                        elif event == "decline":
                            await self._clear()
        except Exception:  # noqa: BLE001 - never log sensitive provider or desktop exception text
            logger.warning("Live desktop interaction was interrupted")
            await self.stop()

    async def _pick(self, window):
        self.last_use = time.monotonic()
        self.sid = "live-" + secrets.token_hex(16)
        try:
            if not await _enabled():
                await self._close()
                return
            self.desktop = _desktop(self.sid, window)
            await self.desktop.open()
            self.target = window.app or window.process
            self._show("ready", "What would you like to do in this window?")
        except ValueError as exc:
            await self._release(str(exc))

    async def command(self, request):
        async with self.lock:
            if self.closed or request.session != self.session:
                raise ValueError("Live has ended. Open it again.")
            if request.action == "close":
                await self._close()
            elif request.action == "stop":
                await self._release()
            elif not self.target or request.revision != self.revision:
                raise ValueError("Live changed. Check the current window and try again.")
            elif request.action == "clear":
                await self._clear()
            elif request.action == "ask":
                await self._ask(request.prompt, request.mode, companion=True)
            else:
                raise ValueError("Unknown Live action.")

    async def _cancel(self):
        job, self.job = self.job, None
        if job and not job.done():
            if self.phase == "acting":
                abort.request_stop(self.sid, reason="user")
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    async def _clear(self):
        await self._cancel()
        if abort.is_stopped(self.sid):
            await self._release()
            return
        self._show("ready", "Ready for your next request.")

    async def _ask(self, prompt, mode, *, companion=False):
        prompt = prompt.strip()
        if mode not in ("guide", "assist") or not 1 <= len(prompt) <= 1500:
            raise ValueError("Enter a request of up to 1,500 characters.")
        await self._cancel()
        if abort.is_stopped(self.sid):
            await self._release()
            return
        self.last_use = time.monotonic()
        if self.prompt:
            self.history.append("Previous request: " + self.prompt)
        self.history = self.history[-5:]
        self.prompt, self.mode = prompt, mode
        self.steps = 0
        self.latency_ms = None
        # Sending from Settings on the same PC puts the companion in front.
        # Let the user return; never raise or select windows on their behalf.
        handoff = companion and not self.desktop.focused()
        self._show("thinking", "Return to the shared window within 10 seconds." if handoff
                   else "Looking at the selected window…")
        self.job = asyncio.create_task(self._run(handoff))

    def _current(self):
        if self.closed or self.job is not asyncio.current_task() or abort.is_stopped(self.sid):
            raise asyncio.CancelledError

    async def _run(self, handoff):
        try:
            if handoff:
                async with asyncio.timeout(10):
                    while not self.desktop.focused():
                        await asyncio.sleep(0.08)
                self._current()
                self._show("thinking", "Looking at the selected window…")
            while True:
                started = time.monotonic()
                self._current()
                async with asyncio.timeout(35):
                    if not await _enabled():
                        raise ValueError("Computer use was turned off.")
                    frame = await self.desktop.inspect()
                    self._current()
                    plan = exact_control(self.prompt, self.mode, frame.elements) if not self.steps else None
                    local = plan is not None
                    if local:
                        # Never include local-only requests or element labels in a later model call.
                        self.prompt = ""
                    else:
                        if self.model == LOCAL:
                            raise ValueError("Use an exact control name, e.g. ‘Show me Save’, or connect ChatGPT.")
                        png = await self.desktop.encode(frame)
                        self._current()
                        result = await _decide(prompt=self.prompt, mode=self.mode, png=png,
                                               elements=frame.elements, history=self.history[-6:], model=self.model)
                        plan = Decision.model_validate(result)
                self._current()
                rect = plan.checked(self.mode, frame)
                # Local matches use controls from the just-completed inspection.
                # No model or network wait: don't recapture the identical frame.
                # Approved inputs still revalidate at dispatch, even for local matches.
                if not local and await self.desktop.changed(frame, plan.model_dump()):
                    raise ValueError("The window changed. Ask again to use the new view.")
                self._current()
                self.latency_ms = round((time.monotonic() - started) * 1000)
                kind = "highlight" if plan.action in INPUT else plan.action
                mark = {"kind": kind, "rect": list(rect), "label": plan.message} if rect else None
                if plan.action not in INPUT:
                    if not local:
                        self.history.append("Answer: " + plan.message)
                    self._show("answer", plan.message, mark=mark)
                    if mark:
                        await self._follow(frame, plan.model_dump())
                    return
                description = plan.describe(rect)
                self.confirm = asyncio.Event()
                self._show("approval", plan.message, mark=mark, approval=description)
                async with asyncio.timeout(APPROVAL_SECONDS):
                    await self.confirm.wait()
                self._current()
                if not await _enabled() or await self.desktop.changed(frame, plan.model_dump()):
                    raise ValueError("The target changed. No new input was sent.")
                self._current()
                await self.desktop.execute(plan.model_dump(), frame)
                self._current()
                if not local:
                    self.history.append("Approved step executed: " + description + ". Check the result; do not repeat it.")
                self.steps += 1
                self._show("thinking", "Checking the result…")
                # Observe the first change locally rather than pay for a model call on every frame.
                for delay in (0.04, 0.08, 0.16, 0.24):
                    await asyncio.sleep(delay)
                    if await self.desktop.changed(frame):
                        break
                else:
                    raise ValueError("No visible change. Check the window before trying anything else.")
                if local:
                    self._show("answer", "Click sent. The window changed.")
                    return
                if self.steps >= MAX_STEPS:
                    self._show("paused", "Step limit reached. Check the result and ask to continue.")
                    return
        except ValidationError:
            self._show("error", "Live couldn't identify a safe next step. Try asking another way.")
        except ValueError as exc:
            self._show("paused", str(exc))
        except TimeoutError:
            self._show("paused", "Live timed out. Ask again when ready.")
        except Exception:  # noqa: BLE001 - never log sensitive provider or desktop exception text
            logger.warning("Live could not complete a desktop step")
            self._show("error", "Live was interrupted. Check the window before continuing.")

    async def _follow(self, frame, plan):
        # Monitor only while a mark is visible. No network traffic on idle frames.
        for delay in (0.12, 0.18, 0.25, *([0.4] * 48)):
            await asyncio.sleep(delay)
            if await self.desktop.changed(frame, plan):
                break
        self._current()
        self._show("answer", self.message)

    async def _watch(self):
        while not self.closed:
            await asyncio.sleep(0.1)
            if self.sid and abort.is_stopped(self.sid):
                await self.stop()
            elif time.monotonic() - self.last_use > IDLE_SECONDS or not safety.escape_available():
                await self.stop(close=True)
                return

    async def _release(self, message=PICK):
        if self.sid and not abort.is_stopped(self.sid):
            abort.request_stop(self.sid, reason="completed")
        await self._cancel()
        if self.desktop:
            await self.desktop.close()
        self.desktop = self.sid = None
        self.history.clear()
        self.target = self.prompt = ""
        self.mode = "guide"
        self.latency_ms = None
        self._show("pick", message)

    async def _close(self):
        self.closed = True
        if self.watchdog and self.watchdog is not asyncio.current_task():
            self.watchdog.cancel()
        if self.bar:
            self.bar.close()
        await self._release()

    async def stop(self, *, close=False):
        async with self.lock:
            if not self.closed:
                if close:
                    await self._close()
                else:
                    await self._release()

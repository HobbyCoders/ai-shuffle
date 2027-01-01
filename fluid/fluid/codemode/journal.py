"""ToolJournal + FrictionDetector — the continual harness's episodic recorders.

Code-mode sessions journal through :class:`CodeModeSession` (executed cells +
conversation events). Before this module, a plain JSON-tool session journaled
nothing and therefore learned nothing — the learning loop only existed behind
``code_mode = true``. The ToolJournal closes that gap: it records the same
episodic shape (user prompts, final assistant replies) plus one entry per tool
call, into the same ``journal.jsonl`` the synthesizer reads, and kicks the
same background synthesis pass at turn boundaries.

Synthesized skills are Python modules for the code-mode kernel — a JSON-mode
session cannot *import* them, but its journals still teach the library
(recurring workflows, corrections, deletions), and everything learned is
available the moment code mode is on. Failure posture matches the rest of the
continual harness: journaling is best-effort and must never break a turn.

:class:`FrictionDetector` is the second recorder here, shared by both surfaces
(``ToolJournal`` for JSON mode, ``CodeModeSession`` for in-kernel calls).
Models rarely self-report an expensive harness mistake, so the harness
detects it MECHANICALLY: a
not-found on a path the model constructed, a tool failing over and over, a
re-read of content already delivered, a no-match search re-run with
near-identical arguments. Each observation lands as a ``friction`` journal
entry carrying the mechanical facts and no interpretation — deciding what the
facts MEAN is the synthesizer's job, not the detector's. Friction does NOT
make the next synthesis pass urgent; it waits for the normal slice like any
other entry.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import weakref
from contextlib import contextmanager
from contextvars import ContextVar
from difflib import SequenceMatcher
from typing import Any, Iterator

from fluid.codemode.continual import Synthesizer
from fluid.codemode.reflection import OWNER, PROMPT_KIND
from fluid.codemode.skills import SkillStore
from fluid.context.screening import clip_redacted, redact_secrets, redact_text
from fluid.tools.view import POINTER_MARK

_log = logging.getLogger(__name__)

_EVENT_CAP = 1_500
_INPUT_CAP = 600
_OUTPUT_CAP = 400

# A <system-reminder> block, closed or cut off before its end tag. The app
# appends its "# Memory" snapshot to the user prompt and the engine adds its
# own reminders; stripping them keeps journaled user entries from echoing saved
# facts.
_REMINDER_RE = re.compile(r"\n*<system-reminder>.*?(?:</system-reminder>|\Z)", re.S)


def strip_reminders(text: str) -> str:
    """``text`` without harness reminder blocks, for learner evidence.

    An unterminated block runs to the end of the text: that is what a
    reminder looks like after a length cap cuts it.
    """
    return _REMINDER_RE.sub("", text or "").strip()


# ── friction detection ──────────────────────────────────────────────────────

#: Journal ``kind`` for a mechanically-detected harness-usage mistake.
FRICTION_KIND = "friction"

#: A pathological turn must not flood the journal — the synthesizer reads a
#: bounded slice, and 40 copies of the same failure would crowd out the rest.
MAX_FRICTION_PER_TURN = 5
#: Consecutive failed calls to ONE tool before the streak counts as friction.
FAIL_STREAK_N = 3

_FRICTION_TEXT_CAP = 300
_FRICTION_ARGS_CAP = 200
#: Argument-similarity threshold for "retried with near-identical arguments".
NEAR_IDENTICAL_RATIO = 0.9

# Not-found diagnostics emitted by the file/search builtins (read.py, edit.py,
# glob.py, grep.py) plus the raw OS phrasing that reaches Bash and MCP tools,
# and the delegated Claude CLI's own Read/Edit/Glob/Grep wording ("File does
# not exist.", "Directory does not exist: ..."). Matched case-insensitively
# against an error result only.
_NOT_FOUND_MARKERS = (
    "file not found:",
    "path not found:",
    "path does not exist:",
    "directory not found:",
    "notebook not found:",
    "no such file or directory",
    "file does not exist",
    "directory does not exist",
)

# Verbatim heads of the repeat-work notes in fluid/tools/builtins/_util.py
# (``unchanged_read_note`` / ``repeat_search_pointer``). The repeat-work
# registries on ToolCtx already did the detection; this hooks their signal
# rather than rebuilding it. tests/unit/test_friction.py pins these against
# the real note text so a rewording there cannot silently unhook us. The last
# one is the delegated Claude CLI's answer to an unchanged re-read.
_REPEAT_MARKERS = (
    "[note: unchanged since your earlier read this session",
    "[identical search already run this session",
    "File unchanged since last read.",
)

# Result bodies that mean "this call found nothing" without being an error.
_EMPTY_MARKERS = ("(no matches)",)

# The argument that names what a pointer-capable tool fetched. A follow-up
# call naming the same target, with any window or options, is a re-request.
_POINTER_SUBJECT = {
    "Read": "file_path", "Grep": "pattern", "Glob": "pattern", "Skill": "name",
}


def _pointer_subject(name: str, input: Any) -> str | None:
    field_name = _POINTER_SUBJECT.get(name)
    if field_name is None or not isinstance(input, dict):
        return None
    value = input.get(field_name)
    return str(value).strip() if value else None


def _clip(text: str, cap: int) -> str:
    """``text`` whitespace-collapsed, redacted, then clipped: friction
    evidence is journaled, and a cut before redaction could leave half a
    credential no later pass recognises."""
    return clip_redacted(" ".join((text or "").split()), cap, mark="…")


def _redacted_json(input: Any, **kwargs: Any) -> str:
    """Tool arguments as JSON, credential-named fields masked first (a
    ``{"password": …}`` value has no shape a text pass could recognise)."""
    input = redact_secrets(input)
    try:
        return json.dumps(input, ensure_ascii=False, default=str, **kwargs)
    except Exception:
        return str(input)


def _compact_args(input: Any) -> str:
    return _clip(_redacted_json(input, sort_keys=True), _FRICTION_ARGS_CAP)


def _looks_empty(text: str) -> bool:
    """Did this (non-error) result find nothing?"""
    if not text:
        return True
    return any(marker in text for marker in _EMPTY_MARKERS)


def _near_identical(a: str, b: str) -> bool:
    if a == b:
        return True
    if not a or not b:
        return False
    return SequenceMatcher(None, a, b).ratio() >= NEAR_IDENTICAL_RATIO


class FrictionDetector:
    """Per-turn, mechanical detection of harness-usage mistakes.

    Fed one ``(name, input, output, is_error)`` tuple per completed tool call —
    from the JSON dispatch seam or from the code-mode host-call bridge — and
    returns the journal entries that call earned (usually none). Four signals:

    ``path_not_found``
        The call failed with a not-found diagnostic about a path. The model
        constructed that path; the harness knows it was wrong.
    ``error_streak``
        ``FAIL_STREAK_N`` consecutive failed calls to the SAME tool in one turn
        (a success by that tool resets its counter).
    ``repeat_work``
        The result carried one of the harness's own repeat-work notes: an
        unchanged re-read, or a search already run verbatim this session.
    ``repeat_after_empty``
        A call that found nothing, immediately followed by a call to the same
        tool with near-identical arguments.
    ``reread_after_pointer``
        A repeat answered with an "already in view" pointer
        (:mod:`fluid.tools.view`), immediately followed by a call to the same
        tool for the same file, pattern or skill: the pointer did not land.
        Pointer hits themselves count as ``repeat_work``.

    Everything is best-effort: :meth:`observe` swallows its own errors, because
    a detector bug must never take down a turn. Nothing here interprets — the
    entries state what happened, and the background synthesizer decides whether
    any of it generalizes.
    """

    def __init__(self) -> None:
        self._max = MAX_FRICTION_PER_TURN
        self._streak_n = FAIL_STREAK_N
        self._recorded = 0
        self._fails: dict[str, int] = {}
        self._empty: dict[str, str] = {}
        self._pointed: dict[str, str] = {}
        self.begin_turn()

    def begin_turn(self) -> None:
        """Reset the per-turn budget and all cross-call state."""
        self._recorded = 0
        self._fails = {}
        self._empty = {}
        self._pointed = {}

    @property
    def count(self) -> int:
        """Friction entries recorded so far this turn."""
        return self._recorded

    def observe(
        self, name: str, input: Any, output: str, is_error: bool
    ) -> list[dict[str, Any]]:
        """Journal entries earned by one completed tool call (often empty)."""
        try:
            return self._observe(name, input, output, is_error)
        except Exception:
            return []

    # ── internals ────────────────────────────────────────────────────────
    def _observe(
        self, name: str, input: Any, output: str, is_error: bool
    ) -> list[dict[str, Any]]:
        name = str(name or "?")
        text = " ".join((output or "").split())
        args = _compact_args(input)
        found: list[dict[str, Any]] = []

        # 4. Empty result retried with near-identical arguments. Evaluated
        #    BEFORE this call updates the "last empty" slot, so the pair is
        #    (previous call, this call).
        previous = self._empty.get(name)
        if previous is not None and _near_identical(previous, args):
            found.append(self._entry(
                name, "repeat_after_empty",
                f"{name} found nothing, then was called again with "
                f"near-identical arguments: {args}",
            ))
        if not is_error and _looks_empty(text):
            self._empty[name] = args
        else:
            self._empty.pop(name, None)

        # 5. The model asked for the same thing again right after a pointer
        #    said it was still above: the pointer did not land. Evaluated
        #    before this call updates the slot, like signal 4.
        subject = _pointer_subject(name, input)
        if subject is not None and self._pointed.get(name) == subject:
            found.append(self._entry(
                name, "reread_after_pointer",
                f"{name} answered with a pointer to an earlier result, then "
                f"was called again for the same target: {args}",
            ))
        pointed = text.startswith(POINTER_MARK)
        if pointed and subject is not None:
            self._pointed[name] = subject
        else:
            self._pointed.pop(name, None)

        # 3. The harness's own repeat-work notes (hooked, not re-derived).
        if pointed or any(marker in text for marker in _REPEAT_MARKERS):
            found.append(self._entry(
                name, "repeat_work",
                f"{name}({args}) returned content already delivered this "
                f"session; the harness noted it as repeat work",
            ))

        # 1. Not-found on a path the model constructed.
        lowered = text.lower()
        if is_error and any(m in lowered for m in _NOT_FOUND_MARKERS):
            found.append(self._entry(
                name, "path_not_found", f"{name}({args}) failed: {text}",
            ))

        # 2. N consecutive failures of one tool within the turn.
        if is_error:
            streak = self._fails.get(name, 0) + 1
            self._fails[name] = streak
            if streak == self._streak_n:
                found.append(self._entry(
                    name, "error_streak",
                    f"{name} failed {streak} times in a row this turn; "
                    f"last error: {text}",
                ))
        else:
            self._fails.pop(name, None)

        room = max(0, self._max - self._recorded)
        found = found[:room]
        self._recorded += len(found)
        return found

    def _entry(self, name: str, signal: str, text: str) -> dict[str, Any]:
        return {
            "kind": FRICTION_KIND,
            "signal": signal,
            "name": name,
            "text": _clip(text, _FRICTION_TEXT_CAP),
        }


def words_of(op: Any, text: str) -> str:
    """What the user themself wrote in the message ``op`` carries, or "".

    The host's own statement (``op.user_words``) decides. Without one, a turn
    or steer that came from the user is theirs, ``submitted_prompt`` (what was
    typed, before a command was expanded) ahead of ``text``."""
    stated = getattr(op, "user_words", None)
    if stated is not None:
        return str(stated).strip()
    if getattr(op, "automatic", False):
        return ""
    if getattr(op, "origin", None) is not None:  # a steer names who speaks
        return text.strip() if op.origin == "user" else ""
    if getattr(op, "source", "user") != "user":
        return ""
    return str(getattr(op, "submitted_prompt", None) or text or "").strip()


def _stamps(op: Any) -> dict[str, Any]:
    """What ``fluid.codemode.standing`` needs of the message: whether the owner
    surely sent it, and when."""
    allow = getattr(op, "user_words_allow", None)
    return {
        "allows": allow is True or (allow is None and getattr(op, "user_words", None) is None),
        "said_at": getattr(op, "user_words_at", None) or getattr(op, "accepted_at", None),
    }


def journal_prompt(recorder: Any, op: Any, text: str, model: str | None) -> None:
    """Journal what started a turn: the user's own words as a ``user`` line,
    anything else as a :data:`PROMPT_KIND` line."""
    words = words_of(op, text)
    if words:
        recorder.record_event("user", words, model, **_stamps(op))
    else:
        recorder.record_event(PROMPT_KIND, text)


def journal_steers(recorder: Any, ops: Any, model: str | None) -> None:
    """Journal the user's own messages among ``ops``, delivered while a turn
    ran. They are often the plainest corrections there are ("no, the other
    file"). Never raises: learning never breaks a turn."""
    from fluid.events.ops import Steer

    if recorder is None:
        return
    for op in ops:
        try:
            words = words_of(op, op.text) if isinstance(op, Steer) else ""
            if words:
                recorder.record_event("user", words, model, mid_turn=True, **_stamps(op))
        except Exception:  # noqa: BLE001
            _log.debug("journaling a mid-turn message failed", exc_info=True)


#: With a journal line's own text this stays within ``standing.MAX_LIMIT_CHARS``.
_REST_CHARS = 5_800


def _rest(text: str, cap: int) -> str:
    """What a message, redacted, says after the first ``cap`` characters. Of a
    very long one the middle is left out, never the end."""
    if len(text) <= cap + _REST_CHARS:
        return text[cap:]
    half = _REST_CHARS // 2 - 2
    return f"{text[cap:cap + half]} … {text[-half:]}"


def conversation_entry(kind: str, text: str, cap: int,
                       model: str | None = None, *, mid_turn: bool = False, allows: bool | None = None,
                       said_at: float | None = None) -> dict[str, Any] | None:
    """The journal line for one conversation event, or None when empty.

    A ``user`` message loses the app's reminders (they are echoes of saved
    facts) and is checked for frustration (behavior.frustration_signal): a
    hit is stamped ``frustration`` so the learner reads the turn as a
    correction. ``model`` (the model the chat was talking to) is stamped on
    a ``user`` entry: a behaviour rule for one model family must come from a
    message to that family, and several chats share one journal. ``mid_turn``
    is stamped on one sent while the agent was working, and ``by`` on every
    one (see :func:`owner_wrote`). ``allows`` and ``said_at`` are what a
    standing permission needs (:func:`_stamps`): a message that is not here
    whole and unchanged gives no leave, and ``rest`` keeps what a long one says
    after ``cap``, for that alone."""
    whole = text or ""
    if kind in ("user", PROMPT_KIND):
        text = strip_reminders(text)
    if not (text or "").strip():
        return None
    # Redacted before the clip (see SkillStore.journal_append), and the owner's
    # words all of them: a part alone may not look like the credential it is from.
    said = redact_text(text) if kind == "user" else ""
    entry: dict[str, Any] = {"kind": kind, "text": said[:cap] or clip_redacted(text, cap)}
    if kind == "user" and model:
        entry["model"] = str(model)[:80]
    if kind == "user":
        entry["by"] = OWNER
        if mid_turn:
            entry["mid_turn"] = True
        if allows is not None:
            rest = _rest(said, cap)
            entry["allows"] = allows and not rest and entry["text"].split() == whole.split()
            if rest:
                entry["rest"] = rest
        if said_at:
            entry["said_at"] = float(said_at)
        from fluid.codemode.behavior import frustration_signal
        try:
            signal = frustration_signal(text)
        except Exception:  # noqa: BLE001 — a detector bug never drops the message
            signal = None
        if signal:
            entry["frustration"] = signal
    return entry


def notify_learner(synthesizer: Any, entry: dict[str, Any]) -> None:
    """Wake the learner after a conversation event. Never raises.

    A finished turn (``assistant``) is the normal synthesis boundary. A
    frustrated user message asks for an early pass, but only once the reply
    it reacts to is in the journal: the next ``assistant`` event kicks."""
    if synthesizer is None:
        return
    try:
        if entry.get("frustration"):
            synthesizer.note_frustration()
        if entry.get("kind") == "assistant":
            synthesizer.kick()
    except Exception:
        pass


def append_friction(
    skills: SkillStore | None,
    entries: list[dict[str, Any]],
) -> None:
    """Write friction entries to the journal. Never raises.

    Deliberately neither ``mark_urgent()`` nor ``kick()``: friction waits for
    the normal ``MIN_NEW_ENTRIES`` slice (a single event is noise), and a
    mid-turn pass would race the rest of the turn's evidence.
    """
    if skills is None or not entries:
        return
    for entry in entries:
        try:
            skills.journal_append(entry)
        except Exception:
            pass


class ToolJournal:
    def __init__(
        self,
        skills: SkillStore,
        synthesizer: Synthesizer | None = None,
        *,
        friction: FrictionDetector | None = None,
    ) -> None:
        self._skills = skills
        self._synthesizer = synthesizer
        self._friction = friction if friction is not None else FrictionDetector()

    @property
    def friction_count(self) -> int:
        """Friction entries recorded this turn (the engine's nudge trigger)."""
        return self._friction.count

    def begin_turn(self) -> None:
        """Turn boundary: reset friction budget and cross-call state."""
        try:
            self._friction.begin_turn()
        except Exception:
            pass

    def record_event(self, kind: str, text: str, model: str | None = None,
                     *, mid_turn: bool = False, **stamps: Any) -> None:
        """Journal a conversation event (``user`` words / ``assistant`` reply /
        a ``prompt`` nobody typed). ``model`` is the model the chat is talking
        to (see conversation_entry)."""
        entry = conversation_entry(kind, text, _EVENT_CAP, model, mid_turn=mid_turn, **stamps)
        if entry is None:
            return
        try:
            self._skills.journal_append(entry)
        except Exception:
            pass
        notify_learner(self._synthesizer, entry)

    def record_tool(
        self, name: str, input: dict[str, Any], output: str, is_error: bool
    ) -> None:
        """Journal one JSON-surface tool call (compact previews only).

        Arguments and output are redacted before they are clipped (see
        SkillStore.journal_append)."""
        entry: dict[str, Any] = {
            "kind": "tool",
            "name": name,
            "input": clip_redacted(_redacted_json(input), _INPUT_CAP),
            "output": clip_redacted(" ".join((output or "").split()), _OUTPUT_CAP),
        }
        if is_error:
            entry["error"] = True
        try:
            self._skills.journal_append(entry)
        except Exception:
            pass
        append_friction(
            self._skills, self._friction.observe(name, input, output, is_error),
        )

    async def aclose(self) -> None:
        if self._synthesizer is not None:
            try:
                await self._synthesizer.drain()
            except Exception:
                pass


class LearnerDrain:
    """A learner's drain in the shape :func:`start_drain` takes, for a session
    that journals without a :class:`ToolJournal` (code mode's
    ``CodeModeSession``), so its close is tracked the same way."""

    def __init__(self, synthesizer: Any | None) -> None:
        self._synthesizer = synthesizer

    async def aclose(self) -> None:
        if self._synthesizer is not None:
            try:
                await self._synthesizer.drain()
            except Exception:
                pass


#: Learner drains started by :func:`start_drain`, held until they finish: an
#: engine that closed is dropped, and nothing else keeps its drain's task.
_DRAINS: set[asyncio.Task] = set()


def start_drain(journal: Any) -> asyncio.Task:
    """``journal.aclose()`` (the learner's drain: session reflection or the
    continuous learner's last pass) as its own task, started once per journal.

    An engine's close runs under the host's short deadline (five seconds),
    while the drain has its own bounded budget (``close_timeout``). Awaiting
    the returned task through :func:`wait_drain` lets that deadline end the
    engine's wait without cancelling a reflection call already paid for. The
    task is kept in :data:`_DRAINS` until it ends, and never raises; a second
    close of the same engine gets the same task."""
    task = getattr(journal, "_drain_task", None)
    if task is None:
        task = asyncio.get_running_loop().create_task(_drain(journal), name="learner-drain")
        _DRAINS.add(task)
        task.add_done_callback(_DRAINS.discard)
        try:
            journal._drain_task = task
        except AttributeError:
            pass
    return task


#: Drains an engine's close has reached :func:`wait_drain` for (weak: a drain
#: leaves with its task).
_AWAITED: "weakref.WeakSet[asyncio.Task]" = weakref.WeakSet()


def close_waiting_on_drain(journal: Any) -> bool:
    """True while an engine's close is waiting in :func:`wait_drain` for the
    drain :func:`start_drain` started for ``journal``, and that drain still
    runs: the close has finished everything else and only reflection is left."""
    task = getattr(journal, "_drain_task", None)
    return task is not None and not task.done() and task in _AWAITED


async def _drain(journal: Any) -> None:
    try:
        await journal.aclose()
    except Exception:
        _log.debug("closing the learner journal failed", exc_info=True)


class _Deferral:
    """One :func:`deferred_drain_waits` block."""

    __slots__ = ("active",)

    def __init__(self) -> None:
        self.active = True


#: Set only in the task running the removal calls (and in tasks those calls
#: start, which inherit it). It stops deferring when that block ends, so a task
#: it started that outlives the block waits for its drains again.
_DEFER: ContextVar[_Deferral | None] = ContextVar("fluid_defer_drain_waits", default=None)

#: The most app shutdown spends waiting for reflection drains, all of them
#: together: well inside a supervisor's kill deadline (30 s at most).
SHUTDOWN_DRAIN_SECONDS = 10.0
#: Of a shutdown drain budget, the part kept back for cancelled drains to
#: unwind before the cutoff (never more than a quarter of the budget).
DRAIN_UNWIND_SECONDS = 0.5


async def wait_drain(task: asyncio.Task) -> None:
    """An engine's close waiting for its drain: shielded, so the host's
    deadline ends only the wait. Inside :func:`deferred_drain_waits` it does
    not wait at all; :func:`finish_drains` waits for every drain at once."""
    deferral = _DEFER.get()
    if deferral is not None and deferral.active:
        return
    _AWAITED.add(task)
    await asyncio.shield(task)


@contextmanager
def deferred_drain_waits() -> Iterator[None]:
    """An engine closed inside this block stops its transport and returns
    without waiting for its learner drain. App shutdown uses it so closing many
    chats in a row never adds one drain wait per chat, and an eviction that
    makes room for a new chat uses it so that chat does not wait. Only the
    current task (and what it starts while the block runs) is affected; any
    other close on the loop, such as a concurrent idle eviction, still waits."""
    deferral = _Deferral()
    token = _DEFER.set(deferral)
    try:
        yield
    finally:
        deferral.active = False
        _DEFER.reset(token)


async def finish_drains(budget: float = SHUTDOWN_DRAIN_SECONDS) -> int:
    """Wait for every learner drain on this loop, then cancel the rest and
    give them time to unwind, all within ``budget`` seconds in total:
    shutdown stops waiting at that cutoff. (An inbox or state write already
    running in a worker thread can still finish after it.) Returns how many
    were cut off.

    The watermark moves only after a reflection's output is stored (see
    fluid.codemode.reflection), so if a cut-off reflection's watermark did
    not advance, the chat's next close retries those turns. A watermark
    write already running in a worker thread can still finish after the
    cutoff, and then those turns count as reflected. Cancelling
    this wait (shutdown itself cancelled) cancels the drains it was waiting
    for, with the same result."""
    loop = asyncio.get_running_loop()
    pending = {t for t in _DRAINS if t.get_loop() is loop and not t.done()}
    if not pending:
        return 0
    budget = max(0.0, budget)
    cutoff = loop.time() + budget
    unwind = min(DRAIN_UNWIND_SECONDS, budget / 4)
    try:
        if budget - unwind > 0:
            _, pending = await asyncio.wait(pending, timeout=budget - unwind)
    except asyncio.CancelledError:
        for task in pending:
            task.cancel()
        raise
    late = {t for t in pending if not t.done()}
    for task in late:
        task.cancel()
    if late:
        _log.info("%d learner reflection(s) cut off at shutdown; those chats reflect "
                  "when they next close", len(late))
        remaining = cutoff - loop.time()
        if remaining > 0:
            await asyncio.wait(late, timeout=remaining)
    return len(late)

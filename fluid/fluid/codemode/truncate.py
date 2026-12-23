"""Result-size policy for code-mode.

A tool result whose serialized text exceeds ``DEFAULT_LIMIT`` bytes should not
be poured into the model's context in full. The kernel keeps the full payload
alive in its persistent namespace behind a ``ResultRef`` handle (see
``vfs.ResultRef`` — a ``str`` subclass with a truncated ``repr``), so the model
slices/parses it in a later ``run_python`` with no further host round-trip and
no token blowup.

The second policy here is the *cell stdout* budget: :func:`fair_share_stdout`
divides a fixed cap across the cell's individual prints instead of keeping the
head of the concatenated stream, so a cell that prints a summary last still
gets to show it.

This module is the tiny, dependency-free policy shared by host and kernel: it
decides *when* a result is large and wraps it, taking the ``ResultRef`` class by
injection to avoid an import cycle (``vfs`` is a top-level module inside the
kernel but ``fluid.codemode.vfs`` on the host).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence

TYPE_CHECKING = False  # every kernel process loads this file, and `typing` costs it megabytes
if TYPE_CHECKING:
    from typing import Any

DEFAULT_LIMIT = 8192  # bytes; results larger than this ride behind a ResultRef


def exceeds(text: str, limit: int = DEFAULT_LIMIT) -> bool:
    """True when ``text``'s UTF-8 size is over ``limit``."""
    return len(text.encode("utf-8", "replace")) > limit


def to_result_ref(
    text: str, ref_cls: Callable[[str], Any], *, limit: int = DEFAULT_LIMIT
) -> Any:
    """Return ``ref_cls(text)`` when ``text`` is large, else ``text`` unchanged.

    ``ref_cls`` is ``vfs.ResultRef``, injected so this module needs no import of
    ``vfs`` (whose import path differs between host and kernel).
    """
    return ref_cls(text) if exceeds(text, limit) else text


class ReadPointer(str):
    """A pointer to a payload the kernel already holds — not the payload.

    A repeat read returns guidance ("it is in ``_refs[7]``") rather than the
    bytes. As a plain ``str`` that guidance is indistinguishable from content
    to code: ``card = Read(...)`` followed by ``card.splitlines()`` would
    quietly iterate the *notice*.

    Subclassing ``str`` keeps everything that made the pointer useful —
    ``print(pointer)`` shows the guidance, f-strings and ``==`` behave, and the
    kernel's ``repr``-based value display still carries the text — while the
    two operations that consume it *as content* raise instead of lying. That is
    the least surprising of the options: refusing every operation would hide
    the guidance the model needs to read, and a silent str keeps the bug.
    """

    #: Registry id of the payload this points at, and the payload's size.
    key: int | None = None
    size: int = 0

    def __new__(cls, text: str, key: int | None = None, size: int = 0):
        obj = super().__new__(cls, text)
        obj.key = key
        obj.size = size
        return obj

    def __repr__(self) -> str:
        # The guidance rides inside the repr: a bare tool call in the last
        # expression of a cell reaches the model through repr(), and the
        # pointer is useless if that is where the text disappears.
        return f"<ReadPointer #{self.key}: {str.__str__(self)}>"

    def _not_content(self, op: str):
        raise TypeError(
            f"{op} on this value would read the pointer text, not the file — "
            f"the content is in the kernel as _refs[{self.key}] "
            f"({self.size:,} bytes). Bind it first: text = _refs[{self.key}]; "
            f"then {op} on text."
        )

    def __iter__(self):
        self._not_content("iteration")

    def splitlines(self, *args, **kwargs):  # noqa: D102 - see _not_content
        self._not_content(".splitlines()")

    def split(self, *args, **kwargs):  # noqa: D102 - see _not_content
        self._not_content(".split()")


def repeat_read_pointer(key: int, size: int) -> ReadPointer:
    """The result a repeat read of an unchanged file gets instead of the bytes.

    A passive "unchanged since your earlier read" note does not stop a
    re-read. This removes the choice: the payload is already alive in the kernel
    under a registry id, so the second read returns the id and the size and
    nothing else. Slicing ``_refs[key]`` costs no host round-trip at all.

    Like :func:`windowed_read_pointer` it leads with the expression to type,
    because a pointer that only *describes* the situation gets read as prose
    and answered with another read.
    """
    return ReadPointer(
        f"unchanged since your earlier read — this value is a pointer, not the "
        f"file. Print only the slice you need: text = _refs[{key}]; "
        f"print(text[:2000]). _refs[{key}] holds all {size:,} bytes; slice it "
        f"instead of re-reading.",
        key=key,
        size=size,
    )


def windowed_read_pointer(
    key: int, size: int, start: int, stop: int | None, *, offset: int = 0
) -> ReadPointer:
    """The result a re-read of an unchanged file at a *new* window gets.

    Keying the pointer only on the exact ``(path, offset, limit)`` window would
    let the same file be re-read at every new offset while the whole file sits
    in the kernel. If the ref contains
    the window, that window is a slice of it — so the answer is the slicing
    expression, spelled out, rather than the lines.

    ``start``/``stop`` are 0-based line bounds within the FILE; ``offset`` is
    the file line the held ref itself starts at (0 when it holds the file
    whole), so a ref built from an earlier windowed read still gets a slice
    expression whose indices are right for *it*.
    """
    lo = start - offset
    hi = "" if stop is None else str(stop - offset)
    span = f"[{lo}:{hi}]"
    last = "end" if stop is None else f"{stop}"
    holds = (
        "the whole file is already in the kernel"
        if not offset
        else "an earlier read covering these lines is already in the kernel"
    )
    return ReadPointer(
        f"unchanged since your earlier read — {holds}: _refs[{key}] "
        f"({size:,} bytes). Lines {start + 1}-{last} are "
        f"_refs[{key}].splitlines(){span} — slice it instead of re-reading.",
        key=key,
        size=size,
    )


# ─── where a cut may fall ───────────────────────────────────────────────────

# ``scheme://[user]:`` then the password, up to the last ``@`` before the host.
# The same pattern as the app's scrubber (``app/core/scrub.py``), which reads
# text only after it was cut; a test keeps the two equal.
_URL_PASSWORD = re.compile(
    r"(?<![A-Za-z0-9+.\-])"
    r"([0-9+.\-]*[A-Za-z][A-Za-z0-9+.\-]*://[^\s:/?#@\"'<>\[\]{}\\^|]*:)"
    r"[^\s/\"'<>\[\]{}\\^|]+"
    r"(?=@)"
)
# How far each side of a cut is searched. A URL whose scheme or ``@`` lies
# further away is not seen, and the cut stays where it was.
CUT_WINDOW = 8192


def _url_at(text: str, pos: int) -> re.Match[str] | None:
    """The URL with a password that a cut at ``pos`` would split, or None."""
    left, right = text[max(0, pos - CUT_WINDOW):max(0, pos)], text[pos:pos + CUT_WINDOW]
    if not left or not right or left[-1].isspace() or right[0].isspace():
        return None
    # A URL holds no whitespace: only the unbroken run around the cut matters.
    start = pos - len(left.rsplit(None, 1)[-1])
    end = pos + len(right.split(None, 1)[0])
    if text.find("@", pos, end) < 0 or text.find("://", start, end) < 0:
        return None
    urls = _URL_PASSWORD.finditer(text, start, end)
    return next((m for m in urls if m.start() < pos <= m.end()), None)


def safe_end(text: str, pos: int) -> int:
    """Where to end a head cut at ``pos``: before a URL password it would split."""
    url = _url_at(text, pos)
    return min(pos, url.end(1)) if url else pos


def safe_start(text: str, pos: int) -> int:
    """Where to start a tail cut at ``pos``: after a URL password whose URL
    would no longer be recognisable from ``pos`` on."""
    url = _url_at(text, pos)
    return url.end() if url and not _URL_PASSWORD.match(text[pos:url.end() + 1]) else pos


# ─── cell stdout budget ──────────────────────────────────────────────────────

DEFAULT_STDOUT_CAP = 8000  # chars of cell stdout that reach the model
_DROP_MARKER = "…[-{n} chars]"
# A truncated print keeps head AND tail (40/60) once its share is at least
# this many chars; below it, head only, as a split would leave two stubs.
_SPLIT_MIN = 400
# The fewest chars of its own text a cut print must keep for the fair share
# to be worth showing. Below it (a cell with hundreds of prints) a piece of
# every print is a column of stubs and ellipses, so the cell shows its first
# and last lines whole instead, with one counted marker between them.
_FAIR_MIN_ROOM = 40
# Share of the head/tail budget the head gets; the tail, where a cell prints
# its summary or verdict, gets the rest.
_HEAD_SHARE = 2 / 5
# The most chars a head or tail gives up to start or end on a line boundary.
_SNAP_MAX = 200
# Chars of a truncated cell's raw stdout the kernel hands the host for the
# spill file (head and tail kept past this, a runaway print loop bounded).
FULL_STDOUT_MAX = 2 * 1024 * 1024


# A failed cell's error text. An exception carries whatever the cell put in
# it (``raise ValueError(diff)``), so the kernel bounds it where the exception
# object is still in hand: each message, note and SyntaxError source line is
# clipped to ERROR_PART_CAP, so one huge part cannot push out the frames or
# the other chain links and group children; the whole rendered error is then
# held to ERROR_CAP as the backstop. The unclipped text rides to the host
# separately (``error_full``) for the spill file and never reaches the model.
ERROR_PART_CAP = 2_000
ERROR_CAP = 8_000
ERROR_SUMMARY_CAP = 300


def clip_part(text: str, limit: int = ERROR_PART_CAP) -> str:
    """``text`` whole when it fits; else its head and tail around a count,
    ``limit`` chars in all."""
    if len(text) <= limit:
        return text
    room = max(0, limit - len(f" …[-{len(text):,} chars]… "))
    head = room * 3 // 4
    start = safe_start(text, len(text) - (room - head))
    head = safe_end(text, head)
    return f"{text[:head]} …[-{start - head:,} chars]… {text[start:]}"


def bound_error(text: str, summary: str, limit: int = ERROR_CAP) -> str:
    """The backstop: ``text`` whole when it fits; else a first line naming the
    exception that ended the cell (``summary``, built from the exception
    object, never parsed from ``text``), then head and a longer tail."""
    if len(text) <= limit:
        return text
    head = safe_end(text, limit // 4)
    start = safe_start(text, len(text) - (limit - limit // 4))
    lead = f"[the cell ended with: {summary}]\n" if summary else ""
    return (
        f"{lead}{text[:head]}\n…[-{start - head:,} chars of the error]…\n"
        f"{text[start:]}"
    )


def bounded_full_stdout(text: str, limit: int = FULL_STDOUT_MAX, *, what: str = "cell stdout") -> str:
    """``text`` held to ``limit`` chars for the spill file, head and tail kept.

    Only a cut result is longer than ``limit`` (the marker pushes it over).
    """
    if len(text) <= limit:
        return text
    half = limit // 2
    dropped = len(text) - 2 * half
    return f"{text[:half]}\n…[{dropped:,} chars of {what} not kept]…\n{text[-half:]}"


# How tools report a failure. Each branch starts with a plain letter, so a search
# skips fast to the few places one can start; a colour code may stand around it.
_FAILURE_RE = re.compile(
    r"F(?<![A-Z_]F)(?:AIL(?:ED|URES?)?|ATAL)\b|P(?<![A-Z_]P)ANIC\b|E(?<![A-Z_]E)RRORS?\b"
    r"|rror(?:\[\w{1,12}\]| [A-Z]{1,6}\d{1,6})?(?:\x1b\[[\d;]{0,12}m){0,3}: |error  |xception: "
    r"|f(?<=\d f)(?<!\D0 f)ail(?:ed|ures?)\b|e(?<=\d e)(?<!\D0 e)rrors?\b|fatal: |panic: "
    r"|npm (?:ERR!|error) |not ok \d|\*\*\* \[|AssertionError\b|Traceback \(most recent call last\)"
    r"|Segmentation fault|command not found|\u2715|\u2716|\u2717|\u2718"
)
_FAILURE_REACH = 80  # chars, more than the longest match
# A longer text is not searched: the time comes out of the cell's own, and a cell
# that runs over loses the kernel. This much takes 0.05 s, at worst 0.2 s.
_FAILURE_SCAN_MAX = 4 * 1024 * 1024


def failure_line(text: str, cuts: Sequence[tuple[int, int]], saved: str) -> int:
    """The line of the first text in ``cuts`` that looks like a failure, as Read
    numbers the lines of ``saved`` (:func:`bounded_full_stdout` of ``text``); -1
    when ``saved`` lacks it or holds only a part, 0 when there is none."""
    half = FULL_STDOUT_MAX // 2
    for start, end in cuts if len(text) <= _FAILURE_SCAN_MAX else ():
        near = _FAILURE_RE.finditer(text, max(0, start - _FAILURE_REACH), end + _FAILURE_REACH)
        hit = next((hit for hit in near if hit.end() > start), None)
        if hit and hit.start() < end:
            at = hit.start()
            if len(text) > FULL_STDOUT_MAX and hit.end() > half:
                # Past the saved head: the line must begin in the saved tail.
                tail = len(text) - half
                if max(text.rfind("\n", tail - 1, at), text.rfind("\r", tail - 1, at)) < 0:
                    return -1
                at -= len(text) - len(saved)
            before = saved[:at].replace("\r\n", "\n")
            return before.count("\n") + before.count("\r") + 1
    return 0


_NAMED_DROPS = 2  # how many of the heaviest drops the notice names
# How many kernel handles the notice names. Refs are created for every result
# of a truncated cell (see ``SPILL_MIN``), so the list has to be able to name
# them all; the ceiling only exists so a cell with fifty calls cannot turn the
# notice into a page.
_NAMED_REFS = 12
# A result the cell did not print in full is worth a handle only if recovering
# it saves a round-trip. Below this, re-running the tool is cheaper than
# reading a line about it.
SPILL_MIN = 512  # bytes


def _drop_marker(dropped: int) -> str:
    return _DROP_MARKER.format(n=dropped)


def _handle_list(refs) -> tuple[str, str]:
    """``(named handles, "and N more" tail)`` for a cell's refs.

    Accepts ``(key, size)`` or ``(key, size, tool_name)``; the tool name is
    included when known, so a cell that made several calls says which result
    each handle holds.
    """
    seen = list(dict.fromkeys(tuple(entry) for entry in refs))
    named = seen[:_NAMED_REFS]
    parts = []
    for entry in named:
        key, size = entry[0], entry[1]
        tool = f" {entry[2]}" if len(entry) > 2 and entry[2] else ""
        parts.append(f"_refs[{key}]{tool} ({size:,} bytes)")
    rest = len(seen) - len(named)
    return ", ".join(parts), (f" (and {rest} more in _refs)" if rest else "")


def _recovery_clause(refs: Sequence[tuple]) -> str:
    """How to get the dropped chars back — a handle, not an instruction to redo.

    A notice that ends at "heaviest drops" reads as "that output is gone" and
    buys a re-run of the tools that produced it. When the payload came from
    tool calls whose full results are alive in the kernel, the recovery is
    free and it should be spelled out.
    """
    handles, more = _handle_list(refs)
    if not handles:
        return (
            " Nothing in this cell is held as a ResultRef, so print less per "
            "cell — slice or summarize — rather than re-running the tools."
        )
    return (
        f" Each tool result this cell produced is held whole in the kernel: "
        f"{handles}{more} — slice it instead of re-running the tools or "
        "re-printing."
    )


def refs_footer(refs) -> str:
    """One line naming the refs a cell's host calls produced, or ``""``.

    Every cell that created refs says so, in one line, whether or not anything
    was cut, so a cell that stayed under the cap still leaves its handles
    discoverable.
    """
    handles, more = _handle_list(refs)
    if not handles:
        return ""
    return (
        f"[refs created this cell: {handles}{more} — the full results are in "
        "the kernel; slice them instead of re-running the tools.]"
    )


def fair_share_stdout(
    segments: list[str],
    cap: int = DEFAULT_STDOUT_CAP,
    *,
    refs: Sequence[tuple] = (),
    cuts: list[tuple[int, int]] | None = None,
) -> str:
    """Fit a cell's prints into ``cap`` chars, fairly, and name the damage.

    A tail-drop (``out[:cap]``) keeps the *first* ``cap`` chars and silently
    loses everything after — which is exactly where a model puts the thing it
    was working towards: the summary, the file list, the verdict. This instead
    max-min fair-shares the budget across ``segments`` (one segment ≈ one
    ``print``): every segment shorter than its share survives whole and frees
    its surplus for the greedy ones, so *something* from every print gets
    through. Each truncated segment keeps its head and carries an inline
    ``…[-N chars]`` marker, and a closing notice names the totals, the budget
    that did the cutting, the heaviest drops, and — when the cell's tool
    results are alive in the kernel — the ``_refs`` handles that hold them
    whole, so the recovery is a slice rather than a re-run.

    ``refs`` is this cell's ``(registry id, size[, tool name])`` tuples, in the
    order the calls happened.

    When the shares are too thin for that (a loop printing hundreds of lines
    leaves each print a few chars), a piece of every print would be a column
    of ellipses with no readable text. The cell then shows its first and last
    lines verbatim with a single counted marker for the lines between; see
    :func:`_head_and_tail`.

    The spans of the joined text left out are added to ``cuts``.

    Markers are paid for out of their own segment's share, so the returned
    payload never exceeds ``cap`` (the closing notice is metadata on top).
    """
    total = sum(len(s) for s in segments)
    if total <= cap or not segments:
        return "".join(segments)
    cap = max(cap, 0)
    cuts = [] if cuts is None else cuts

    # Max-min fair share: hand out the budget shortest-first, redistributing
    # every unused char to the segments still waiting.
    keep: dict[int, int] = {}
    remaining = cap
    order = sorted(range(len(segments)), key=lambda i: len(segments[i]))
    for pos, index in enumerate(order):
        share = remaining // (len(order) - pos)
        keep[index] = min(len(segments[index]), share)
        remaining -= keep[index]

    plural = "print" if len(segments) == 1 else "prints"
    # Each cut print pays for its marker (and the newline that closes the
    # line) out of its own share, so the payload stays inside the cap even
    # when every print is cut.
    reserves = {
        index: len(_drop_marker(len(segment) - keep[index])) + 1
        for index, segment in enumerate(segments)
        if keep[index] < len(segment)
    }
    if any(keep[i] - r < _FAIR_MIN_ROOM for i, r in reserves.items()):
        payload, kept_chars, cut_lines = _head_and_tail("".join(segments), cap, cuts)
        notice = (
            f"…[stdout truncated: kept {kept_chars} of {total} chars across "
            f"{len(segments)} {plural} — one cell's stdout budget is {cap:,} "
            f"chars, too few to show a piece of every print, so the first and "
            f"last lines are shown and the {cut_lines:,} between them cut."
            f"{_recovery_clause(refs)}]"
        )
        return payload.rstrip("\n") + "\n" + notice

    parts: list[str] = []
    drops: list[tuple[int, int]] = []  # (1-based print number, chars dropped)
    kept_chars = 0
    for index, segment in enumerate(segments):
        budget = keep[index]
        if budget >= len(segment):
            parts.append(segment)
            kept_chars += len(segment)
            continue
        room = budget - reserves[index]
        # A share big enough to split keeps the print's tail too: a printed
        # command result or log ends with its error or summary.
        tail_n = (room * 3) // 5 if room >= _SPLIT_MIN else 0
        head = segment[:safe_end(segment, room - tail_n)]
        tail = segment[safe_start(segment, len(segment) - tail_n):] if tail_n else ""
        marker = _drop_marker(len(segment) - len(head) - len(tail))
        if tail:
            parts.append(head + marker + "\n" + tail)
        else:
            parts.append(head + marker + "\n")
        kept_chars += len(head) + len(tail)
        drops.append((index + 1, len(segment) - len(head) - len(tail)))
        before = sum(len(s) for s in segments[:index])
        cuts.append((before + len(head), before + len(segment) - len(tail)))

    heaviest = sorted(drops, key=lambda d: -d[1])[:_NAMED_DROPS]
    named = ", ".join(f"print {n} (-{d})" for n, d in heaviest)
    notice = (
        f"…[stdout truncated: kept {kept_chars} of {total} chars across "
        f"{len(segments)} {plural} — one cell's stdout budget is {cap:,} "
        f"chars; heaviest drops: {named}.{_recovery_clause(refs)}]"
    )
    return "".join(parts).rstrip("\n") + "\n" + notice


def _lines_cut_marker(lines: int, chars: int) -> str:
    return f"…[{lines:,} lines cut, {chars:,} chars]…\n"


def _head_and_tail(text: str, cap: int, cuts: list[tuple[int, int]]) -> tuple[str, int, int]:
    """``text``'s first and last lines verbatim inside ``cap`` chars, with one
    counted marker for the lines between them.

    Returns ``(payload, chars of text kept, lines not shown in full)``. The
    tail is the last ``1 - _HEAD_SHARE`` of the room and the head is the rest,
    so the whole budget is spent and the final chars (a verdict, a summary)
    always arrive. Each side is trimmed back to a line boundary when that
    costs at most ``_SNAP_MAX`` chars; otherwise it keeps a clipped piece of a
    long line rather than giving the room away.
    """
    total_lines = text.count("\n") + (0 if text.endswith("\n") else 1)
    # One char for the newline that closes a head cut mid-line.
    room = cap - len(_lines_cut_marker(total_lines, len(text))) - 1
    if room <= 0:
        return _lines_cut_marker(total_lines, len(text))[:cap], 0, total_lines

    head_share = int(room * _HEAD_SHARE)
    tail_start = len(text) - (room - head_share)
    # The last line (and any blank lines after it) arrives whole whenever it
    # fits beside the first line, or beside the head's share when the first
    # line is longer than that: a verdict line must not lose its start.
    first_len = (text.find("\n") + 1) or len(text)
    last_start = text.rfind("\n", 0, len(text.rstrip())) + 1
    last_len = len(text) - last_start
    if last_len <= room - min(first_len, head_share):
        tail_start = min(tail_start, last_start)
    # When both lines fit, the first one arrives whole too: the tail's extra
    # context gives way to it (and stays at or before the last line).
    if first_len + last_len <= room:
        tail_start = max(tail_start, len(text) - (room - first_len))
    # The first line that starts inside the tail window; earlier when the
    # window already starts on a line. Never onto blank lines alone.
    newline = text.find("\n", tail_start - 1, len(text) - 1)
    if (newline != -1 and newline + 1 - tail_start <= _SNAP_MAX
            and text[newline + 1:].strip()):
        tail_start = newline + 1
    # The head takes whatever the tail left, snapping happens there too.
    head_end = room - (len(text) - tail_start)
    newline = text.rfind("\n", 0, head_end)
    if newline != -1 and head_end - (newline + 1) <= _SNAP_MAX:
        head_end = newline + 1
    head_end, tail_start = safe_end(text, head_end), safe_start(text, tail_start)

    head, tail = text[:head_end], text[tail_start:]
    cuts.append((head_end, tail_start))
    # Lines wholly inside the head end with a newline before head_end; lines
    # wholly inside the tail start just after a newline at tail_start - 1 or
    # later (a final newline starts no line).
    shown = text.count("\n", 0, head_end) + text.count("\n", tail_start - 1, len(text) - 1)
    cut_lines = total_lines - shown
    kept = len(head) + len(tail)
    close = "\n" if head and not head.endswith("\n") else ""
    marker = _lines_cut_marker(cut_lines, len(text) - kept)
    return head + close + marker + tail, kept, cut_lines

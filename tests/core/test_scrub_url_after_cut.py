"""URL scrubbing still works on tool output that was cut to a size limit first.

Every check runs the real cut, then the real scrubber. All values are made up.
"""

from __future__ import annotations

import re
import time

import pytest
from fluid.codemode import SubprocessKernel, truncate
from fluid.codemode.truncate import (
    CUT_WINDOW,
    bound_error,
    clip_part,
    fair_share_stdout,
    safe_end,
    safe_start,
)
from fluid.tools import hardening
from fluid.tools.builtins import grep, read
from fluid.tools.registry import ToolCtx
from fluid.tools.spill import cut

from app.core import coordinator_files, monitor_spawn, scrub
from app.core.attachment_read import read_attachment
from app.core.query_streaming import truncate_large_payload
from app.core.scrub import scrub_url_credentials_text
from app.mcp import builtin_tools

# No three characters in a row of a password occur anywhere else in the texts.
PASSWORDS = {
    "plain": "ExampleCase",
    "percent": "Ex%40mp%2FCa%3Ase",
    "at_and_colon": "Ex@mp:Ca@Se",
    "long": "Ex4Mp" * 60,
}


def _leftover(out: str, password: str) -> str:
    """The first piece of ``password`` still readable after scrubbing."""
    out = scrub_url_credentials_text(out)
    size = min(3, len(password))
    pieces = (password[i:i + size] for i in range(len(password) - size + 1))
    return next((p for p in pieces if p in out), "")


def _one_print(text: str) -> str:
    return fair_share_stdout([text], 2000)


def _many_prints(text: str) -> str:
    # Too many prints for a share each: the cell shows its first and last lines.
    return fair_share_stdout([text, *["row\n"] * 200], 2000)


def _many_prints_last(text: str) -> str:
    return fair_share_stdout([*["row\n"] * 200, text], 2000)


CUTS = {
    "one_print": _one_print,
    "many_prints": _many_prints,
    "many_prints_last": _many_prints_last,
    "error_part": lambda t: clip_part(t, 2000),
    "error": lambda t: bound_error(t, "ValueError: x", 2000),
    "spill": lambda t: cut(t, 2000),
    "tool_error": hardening.scrub_error_text,
    "grep_line": grep._clip,
    "monitor": lambda t: monitor_spawn._summarize([t], budget=2000),
    "app_logs": lambda t: builtin_tools._clip(t, 2000),
    "display": truncate_large_payload,
}


def _boundaries(cutter) -> list[int]:
    """Where ``cutter`` cuts a long text, as offsets from its start or (negative) end."""
    marks = "".join(chr(0x4E00 + i) for i in range(6000))
    shown = [marks.index(c) for c in cutter(marks) if c in marks]
    ends = [i + 1 for i, nxt in zip(shown, [*shown[1:], None]) if nxt != i + 1]
    starts = [i for i, prev in zip(shown, [None, *shown]) if prev != i - 1]
    return [e for e in ends if e != 6000] + [s - 6000 for s in starts if s]


@pytest.mark.parametrize("password", PASSWORDS.values(), ids=PASSWORDS)
@pytest.mark.parametrize("user", ["bob", ""])
@pytest.mark.parametrize("name", CUTS)
def test_every_cut_position_is_still_scrubbed(name, user, password):
    cutter = CUTS[name]
    url = f"s3+x://{user}:{password}@db/app"
    boundaries = _boundaries(cutter)
    assert boundaries
    for boundary in boundaries:
        # Every position of the cut in the URL, '://', ':' and '@' included.
        for inside in range(-1, len(url) + 2):
            before = (boundary if boundary > 0 else 6000 + boundary) - inside
            text = "q" * (before - 1) + " " + url + " "
            text += "s" * (6000 - len(text))
            assert len(text) == 6000
            assert _leftover(cutter(text), password) == "", (boundary, inside)


def test_the_reported_print_is_scrubbed():
    for pad in range(4700, 4860):
        text = "x" * 7200 + "\n" + "q" * 1000 + " pg://bob:ExampleCase@db/app " + "s" * pad + "\n"
        assert _leftover(fair_share_stdout([text], 8000), "ExampleCase") == "", pad


def test_several_urls_on_one_line():
    line = ",".join(f"pg://u{i}:Ex4Mp{i:03d}Ca5E@h{i}" for i in range(400))
    for limit in range(1500, 1560):
        for out in (fair_share_stdout([line], limit), cut(line, limit), clip_part(line, limit)):
            out = scrub_url_credentials_text(out)
            assert not re.search("Ex4|x4M|4Mp|Ca5|a5E", out), limit
            assert "pg://u0:***@h0," in out


async def test_a_real_cell_is_scrubbed(tmp_path):
    async def no_tools(name, kwargs):
        raise AssertionError(name)

    kernel = SubprocessKernel()
    await kernel.start()
    try:
        for pad in (4766, 4770, 4774, 4778):
            text = f"'q' * 8200 + ' pg://bob:ExampleCase@db/app ' + 's' * {pad}"
            for code in (f"print({text})", f"raise ValueError({text})"):
                done = await kernel.exec(code, timeout=20, on_host_call=no_tools)
                shown = done.stdout + (done.error or "")
                assert "chars" in shown
                assert _leftover(shown, "ExampleCase") == ""
        for lead in range(7960, 8000, 3):
            code = f"'q' * {lead} + ' pg://bob:ExampleCase@db/app ' + 's' * 500"
            done = await kernel.exec(code, timeout=20, on_host_call=no_tools)
            assert "value repr truncated" in done.value_repr
            assert _leftover(done.value_repr, "ExampleCase") == ""
        # The kernel's handle for a large result previews its first characters.
        for lead in range(165, 200, 3):
            code = f"ResultRef('q' * {lead} + ' pg://bob:ExampleCase@db/app')"
            done = await kernel.exec(code, timeout=20, on_host_call=no_tools)
            assert "preview=" in done.value_repr
            assert _leftover(done.value_repr, "ExampleCase") == ""
    finally:
        await kernel.stop()


async def test_a_long_line_in_a_read_file_is_scrubbed(tmp_path):
    path = tmp_path / "config.txt"
    for lead in range(1973, 2002):
        path.write_text("q" * lead + " pg://bob:ExampleCase@db/app\nnext\n", encoding="utf-8")
        ctx = ToolCtx(cwd=str(tmp_path))
        attached = await read_attachment({"file_path": path.name}, ctx, root=tmp_path)
        for shown in (read._read_text(path, 1, None)[0], attached.text):
            assert "[line truncated]" in shown and "2\tnext" in shown
            assert _leftover(shown, "ExampleCase") == ""


def test_a_long_line_found_by_a_project_search_is_scrubbed(tmp_path, monkeypatch):
    monkeypatch.setattr(coordinator_files, "authorized_path", lambda raw: (tmp_path, tmp_path))
    for lead in range(1973, 2002):
        (tmp_path / "config.txt").write_text("q" * lead + " pg://bob:ExampleCase@db/app\n", encoding="utf-8")
        shown = coordinator_files._search("Grep", {"pattern": "qqq"}).text
        assert "config.txt:1:qqq" in shown
        assert _leftover(shown, "ExampleCase") == ""


def _log_summary(tmp_path, content: bytes) -> str:
    (tmp_path / "run.log").write_bytes(content)
    return monitor_spawn.settle_monitor_task(
        exit_code=0, lines=[], command="run > run.log", cwd=str(tmp_path),
        session_id=None, task_id="t", serves=False,
    )[1]


@pytest.mark.parametrize("password", [*PASSWORDS.values(), "Ex\x1b[1mamp\x1b[0mle", "Exéé€mple"],
                         ids=[*PASSWORDS, "colored", "multi_byte"])
@pytest.mark.parametrize("user", ["bob", ""])
def test_the_end_of_a_command_log_is_scrubbed(tmp_path, user, password):
    url = f" pg://{user}:{password}@db/app ".encode()
    for inside in range(len(url) + 1):
        tail = url[inside:] + b"s" * (monitor_spawn._LOG_TAIL_BYTES - len(url) + inside)
        shown = _log_summary(tmp_path, b"q" * 9000 + url[:inside] + tail)
        assert "earlier lines omitted" in shown and shown.endswith("sss")
        assert _leftover(shown, re.sub(r"\x1b\[\d*m", "", password)) == "", inside


def test_the_end_of_an_ordinary_command_log_is_shown_as_before(tmp_path):
    size = monitor_spawn._LOG_TAIL_BYTES
    url = "pg://bob:ExampleCase@db/app"
    for text in ("é€😀" * 900, "row 1\n" * 900, "x" * 9000, f"{'row 1 ' * 900}{url} ", "short", f"{url}\n"):
        for pad in range(12):
            raw = text.encode() + b"s" * pad
            before = raw[-size:].decode("utf-8", errors="replace").strip()
            prefix = "... [earlier lines omitted] ...\n" if len(raw) > size else ""
            shown = _log_summary(tmp_path, raw)
            assert shown == f"(no buffered output; tail of run.log)\n{prefix}{before}"


# ── what stays exactly as it was ─────────────────────────────────────────────


def test_a_url_inside_the_kept_text_is_shown_as_printed():
    url = "pg://bob:ExampleCase@db/app"
    text = f"{url} " + "x " * 3000 + f"\n-{url}"
    for out in (fair_share_stdout([text], 2000), cut(text, 2000), clip_part(text), bound_error(text, "", 2000)):
        assert out.count(url) == 2


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8080/a@b",  # a port
        "https://bob@db/app",  # a user, no password
        "git@example.com:team/repo.git",
        "mail bob:x@example.com",
        "http://h:80\"b@c",
    ],
)
def test_text_that_only_resembles_a_credential_does_not_move_a_cut(url):
    text = "q " * 50 + url + " s" * 50
    for pos in range(len(text) + 1):
        assert safe_end(text, pos) == safe_start(text, pos) == pos


def test_a_cut_moves_only_as_far_as_it_must():
    text = "see -pg://bob:p@ss@db/app"
    at = {name: text.index(part) for name, part in {
        "url": "-pg", "g": "g://", "user": "bob", "password": "p@ss", "host": "@db"}.items()}
    for pos in range(len(text) + 1):
        in_password = at["password"] < pos <= at["host"]
        assert safe_end(text, pos) == (at["password"] if in_password else pos)
        # A tail that still opens with a scheme is recognised by the scrubber.
        lost = at["g"] < pos < at["host"]
        assert safe_start(text, pos) == (at["host"] if lost else pos)


def test_counts_describe_the_text_that_is_shown():
    for pad in range(960, 1010):
        text = "q" * 3000 + " pg://bob:ExampleCase@db/app " + "s" * pad
        stdout, notice = fair_share_stdout([text], 2000).split("\n…[stdout truncated: kept ")
        assert len(stdout) <= 2000
        for out, marker in (
            (cut(text, 2000), r"\n\.\.\. \[(\d+) chars truncated\] \.\.\.\n"),
            (clip_part(text, 2000), r" …\[-([\d,]+) chars\]… "),
            (stdout, r"…\[-(\d+) chars\]\n"),
        ):
            head, dropped, tail = re.split(marker, out)
            assert text.startswith(head) and text.endswith(tail)
            assert len(head) + len(tail) + int(dropped.replace(",", "")) == len(text)
        assert int(notice.split()[0]) == len(head) + len(tail)


def test_the_window_is_the_limit():
    # Scheme to '@' within CUT_WINDOW of the cut on each side: handled.
    # Further away the cut stays where it was.
    for size, found in ((CUT_WINDOW - 100, True), (CUT_WINDOW + 100, False)):
        text = "pg://bob:" + "Ex4Mp" * (size // 5) + "@db"
        assert (safe_start(text, len(text) - 10) != len(text) - 10) is found
        assert (safe_end(text, 20) != 20) is found


def test_the_harness_and_the_scrubber_use_the_same_pattern():
    assert truncate._URL_PASSWORD.pattern == scrub._URL_CREDENTIALS_RE.pattern
    assert truncate._URL_PASSWORD.flags == scrub._URL_CREDENTIALS_RE.flags


def test_a_cut_costs_the_same_however_long_the_text_is():
    text = ("a://b:" + "c" * 4000) * 4000  # 16 MB, no space to stop at
    start = time.perf_counter()
    for pos in range(len(text) // 2, len(text) // 2 + 100):
        safe_end(text, pos)
        safe_start(text, pos)
    assert time.perf_counter() - start < 2  # about 0.05 s; a scan of the text takes far longer

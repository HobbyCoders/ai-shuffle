"""A cut cell stdout says so when the part left out looks like it holds a failure.

Only that sentence is new. The digests below are of whole results recorded on
main b731167bb, before the sentence existed: with it taken out again, every
result must still be that text, byte for byte.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fluid.codemode import truncate
from fluid.codemode.session import CodeModeSession
from fluid.permissions.engine import PermissionEngine
from fluid.tools import spill
from fluid.tools.builtins import bash, read
from fluid.tools.registry import ToolCtx, ToolRegistry

HINT = "The cut part has lines that look like failures"
AT = re.compile(rf"\. {HINT}; the first is at line (\d+) of the saved file\.\]")


def _ctx(tmp_path: Path) -> ToolCtx:
    # A path of fixed length: Bash's own cut marker names a file under it, and
    # the notice counts the marker's characters.
    state = tmp_path / ("s" * (240 - len(str(tmp_path))))
    return ToolCtx(cwd=str(tmp_path), session_id="sess", extra={"harness_state_root": state})


class _Loop:
    """The minimal ``loop`` surface ``CodeModeSession.run_python`` reads."""

    def __init__(self, registry: ToolRegistry, ctx: ToolCtx) -> None:
        self.registry, self.ctx, self.hooks = registry, ctx, None
        self.permissions = PermissionEngine("never_ask")

    async def _emit(self, event) -> None:
        pass


async def _cell(tmp_path: Path, code: str) -> str:
    registry = ToolRegistry()
    registry.register_builtin(bash.SPEC, bash.handler)
    session = CodeModeSession(registry)
    try:
        outcome = await session.run_python(
            sid="s1", turn_id="t1", input={"code": code, "timeout": 60},
            loop=_Loop(registry, _ctx(tmp_path)),
        )
    finally:
        await session.aclose()
    return outcome.text


# 1,500 lines of a test run, six failures in the middle.
_RUN = (
    "rows = [f'FAILED tests/test_mod.py::test_{i} - assert 1 == 2' if 700 <= i < 706 else\n"
    "        f'tests/test_mod.py::test_{i:04d} PASSED' + ' ' * PAD + '[ok]' for i in range(1500)]\n"
)
_LOOP = _RUN.replace("PAD", "4") + "for row in rows: print(row)\n"


def _bash(tmp_path: Path, rows: int) -> str:
    script = tmp_path / "suite.py"
    script.write_text(_RUN.replace("PAD", "4").replace("1500", str(rows)) + "print('\\n'.join(rows))\nraise SystemExit(1)\n")
    return f"from tools.Bash import Bash\nprint(Bash(command={f'{sys.executable} {script}'!r}))\n"


# name -> (code, sha256 of main's whole result, line the hint names or None)
CASES = {
    "many prints": (_LOOP, "655b1b5d4941b2779e8d767320c1258358ba4b16349ea8f7d42daf5ee0929099", 701),
    "one print": (_RUN.replace("PAD", "4") + "print('\\n'.join(rows))\n", "f8707e752cc983204597324ab0113dbd0db16378fd002a440fe77edeec8fe2e9", 701),
    "several prints": (
        "for n in range(4): print('ok\\n' * 3000 + ('ERROR: disk\\n' if n == 2 else '') + 'ok\\n' * 3000)\n",
        "b2330bddd00f13978ca50f94f070f74252387094f41b7beb9aa3e5c82210c3b7", 15_003),
    "no failure": (_LOOP.replace("FAILED ", "passed "), "655b1b5d4941b2779e8d767320c1258358ba4b16349ea8f7d42daf5ee0929099", None),
    "failure in view": ("print('ERROR: a\\n' + 'ok\\n' * 9000 + 'ERROR: b')\n", "d1fa74282ff9ccb76bcbd3a475b34a638312ec358b45bb893e0dda1f62b0b34b", None),
    # The cell gets all of Bash's output here, and only its head and tail below.
    "bash whole": (1_000, "8e28f0bbcb5e7dfb02534197a1a6490f552b6b9d6b109ddfbd9a54bb069a7d97", 701),
    "bash cut first": (1_500, "7a8d34faae2ed2412d1fd3d678d2ea1a71f0a507e7217e3589a3d33666b09b18", None),
}


@pytest.mark.parametrize("name", CASES)
async def test_only_the_sentence_is_new(tmp_path, name) -> None:
    code, recorded, line = CASES[name]
    if isinstance(code, int):
        if sys.platform == "win32":
            pytest.skip("the recording holds LF output")
        code = _bash(tmp_path, code)
    text = await _cell(tmp_path, code)
    found = AT.search(text)
    plain = AT.sub("]", text).replace(str(_ctx(tmp_path).extra["harness_state_root"]), "<state>")
    plain = re.sub(r"run_python-[0-9a-f]{12}", "run_python-<hash>", plain)
    assert hashlib.sha256(plain.encode()).hexdigest() == recorded
    assert (int(found[1]) if found else None) == line
    assert (HINT in text) == (line is not None)


# ── the line number, checked with the real Read ────────────────────────────


@pytest.mark.parametrize("filler", [
    "ok\\n", "ok\\r\\n", "10%\\r", "a\\fb\\n", "a\\x0b\\x1c\\x85b\\n", "a\\u2028b\\u2029c\\n", "caf\\udce9\\n", "\\r\\r\\n", "x",
], ids=ascii)
async def test_read_finds_the_failure_at_the_named_line(tmp_path, filler) -> None:
    code = f'f = "{filler}"\nprint(f * 7000 + "\\n" + "ERROR: disk\\n" + f * 7000)\n'
    text = await _cell(tmp_path, code)
    path = re.search(r"saved to (.+?\.txt)", text)[1]
    page = await read.handler(
        {"file_path": path, "offset": int(AT.search(text)[1]), "limit": 1}, _ctx(tmp_path))
    assert page.text.splitlines()[0].split("\t")[1] == "ERROR: disk"


@pytest.mark.parametrize("before, after, known", [
    (10, 3_000_000, True), (3_000_000, 100_000, True), (1_500_000, 1_500_000, False),
])
async def test_over_the_saved_size_only_a_saved_line_is_named(tmp_path, before, after, known) -> None:
    code = (f"print('ok\\n' * 3000 + 'o' * {before} + '\\nERROR: disk\\n' + 'o' * {after})\n")
    text = await _cell(tmp_path, code)
    assert f". {HINT}" in text and bool(AT.search(text)) is known
    if known:
        path = re.search(r"saved to (.+?\.txt)", text)[1]
        page = await read.handler(
            {"file_path": path, "offset": int(AT.search(text)[1]), "limit": 1}, _ctx(tmp_path))
        assert page.text.splitlines()[0].split("\t")[1] == "ERROR: disk"
    else:
        assert f". {HINT}.]" in text


@pytest.mark.parametrize("line, word", [
    ("ERROR: failed", "ERROR"), ("error: failed", "error: "), ("12 failed", "12 failed")])
@pytest.mark.parametrize("where", ["saved head ends", "saved tail starts"])
def test_a_failure_the_saved_file_holds_only_in_part_gets_no_number(line, word, where) -> None:
    half, seen = truncate.FULL_STDOUT_MAX // 2, []
    for inside in range(-20, 21):  # chars of the line before the edge
        if where == "saved head ends":
            text = "x\n" * (half // 2 - 20) + "y" * (39 - inside) + f"\n{line}\n" + "ok\n" * 600_000
        else:
            text = "ok\n" * 600_000 + f"{line}\n"
            text += "z" * (half - len(line) - 1 + inside)
        saved = truncate.bounded_full_stdout(text)
        number = truncate.failure_line(text, [(9, len(text) - 9)], saved)
        assert number == -1 or saved.split("\n")[number - 1].startswith(word), (inside, number)
        seen.append(number > 0)
    assert True in seen and False in seen


async def test_without_a_saved_file_no_line_or_file_is_named(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(spill, "write_spill", lambda *_a, **_k: None)
    text = await _cell(tmp_path, _LOOP)
    assert f"\n[{HINT}.]\n" in text
    assert "saved" not in text


async def test_a_cell_that_ran_out_of_time_gets_the_hint_too(tmp_path) -> None:
    if sys.platform == "win32":
        pytest.skip("its output is lost there")
    registry, ctx = ToolRegistry(), _ctx(tmp_path)
    session = CodeModeSession(registry)
    try:
        outcome = await session.run_python(
            sid="s1", turn_id="t1", loop=_Loop(registry, ctx),
            input={"code": _LOOP + "while True: pass\n", "timeout": 1})
    finally:
        await session.aclose()
    assert "exceeded 1.0s" in outcome.text and AT.search(outcome.text)[1] == "701"


# The kernel's own code in a process of its own: it locks its process down. A
# real SIGINT, as the host sends at a cell's deadline, lands inside the scan.
_INTERRUPTED = r"""
import json, signal, sys
from fluid.codemode import _runner
signal.signal(signal.SIGINT, signal.default_int_handler)
_runner._boot({}, lambda *a, **k: None)
hit, long = "print('ok\\n' * 5000 + 'ERROR: job failed\\n' + 'ok\\n' * 5000)", "print('f' * 100_000)"
run = lambda code: _runner._dispatch("exec", {"code": code})
replies = [run(long), run(hit)]
scan, interrupt = _runner.truncate.failure_line, signal.raise_signal
def interrupted(*args):
    interrupt(signal.SIGINT)
    return scan(*args)
_runner.truncate.failure_line = interrupted
replies += [run(long), run(hit)]
_runner.truncate.failure_line = scan
replies.append(run(hit))
print(json.dumps(replies))
"""


def test_an_interrupted_scan_costs_the_hint_and_nothing_else() -> None:
    root = Path(truncate.__file__).parents[2]
    done = subprocess.run([sys.executable, "-c", _INTERRUPTED], cwd=root, capture_output=True, text=True,
                          timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    long, hit, long_cut_short, hit_cut_short, after = json.loads(done.stdout)
    assert (hit["stdout_failure_line"], long["stdout_failure_line"]) == (5_001, 0)
    # Never the line of the cell before, and the output as if nothing happened.
    assert hit_cut_short == hit | {"stdout_failure_line": 0}
    assert long_cut_short == long and long["stdout"].startswith("fff")
    assert after == hit


# ── what counts, and where ─────────────────────────────────────────────────


@pytest.mark.parametrize("line", [
    "FAILED a.py::b", "a.py::b FAILED [ 40%]", "\x1b[31mFAILED\x1b[0m a", "--- FAIL: TestX", "ERROR: x",
    "ValueError: x", "error: x", "\x1b[31merror\x1b[0m: x", "error[E0308]: x", "a.ts(3,5): error TS2322: x",
    "java.lang.RuntimeException: x", "E   AssertionError", "2 failed, 9 passed", "10 errors", "fatal: x",
    "panic: x", "npm error code ERESOLVE", "npm ERR! code 1", "not ok 3 - x", "make: *** [all] Error 2",
    "  3:5  error  x  no-undef", "Traceback (most recent call last):", "\u2717 x", "sh: x: command not found",
])
def test_the_usual_ways_to_report_a_failure_are_seen(line) -> None:
    text = f"ok\n{line}\nok\n"
    assert truncate.failure_line(text, [(3, 4 + len(line))], text) == 2


@pytest.mark.parametrize("line", [
    "0 failed, 9 passed", "0 errors", "XFAIL x", "error_count = 0", "except ValueError:", "def fail(x):", "FAILED_COUNT",
])
def test_these_are_not(line) -> None:
    assert truncate.failure_line(f"ok\n{line}\nok\n", [(0, len(line) + 7)], "") == 0


@pytest.mark.parametrize("prints", [
    [f"row {i}\n" for i in range(3_000)],  # first and last lines
    [f"FAILED {i}\n" + f"row {i}\n" * 2_000 + f"FAILED {i}\n" for i in range(4)],  # a share of each
])
def test_the_recorded_cuts_are_what_the_result_lacks(prints) -> None:
    text, cuts = "".join(prints), []
    out = truncate.fair_share_stdout(prints, cuts=cuts)
    left = "".join(text[a:b] for a, b in zip([0, *(b for _, b in cuts)], [*(a for a, _ in cuts), len(text)]))
    shown = re.sub(r"…\[.*?\](?:…\n|\n)", "", out.rpartition("…[stdout")[0])
    assert shown == left and f"kept {len(left)} of" in out
    assert truncate.failure_line(text, cuts, text) == 0


@pytest.mark.parametrize("many", [False, True])
@pytest.mark.parametrize("side", ["head", "tail"])
def test_a_cut_moved_for_a_url_password_is_the_cut_that_counts(side, many) -> None:
    """A cut keeps a URL password whole, so text beside it changes sides."""
    url = "db://user:" + "ERROR-" * 40 + "@host/x"
    moved = 0
    for shift in range(0, 400, 7):
        # The only failure-like text is in the password, across either edge.
        rows = [f"row {i:05d}\n" for i in range(4_000)]
        if many:
            rows[290 if side == "head" else -446] = f"{'a' * shift} {url} {'a' * (400 - shift)}\n"
        else:
            fill = "a" * (3_000 + shift) if side == "head" else "a" * (4_600 + shift)
            rows = [f"{fill} {url} {'b' * 30_000}\n" if side == "head" else f"{'b' * 30_000} {url} {fill}\n"]
        text, cuts = "".join(rows), []
        out = truncate.fair_share_stdout(rows, cuts=cuts)
        shown = out.rpartition("…[stdout")[0]
        in_view = shown.count("ERROR-")
        [(start, end)] = cuts
        assert in_view == text[:start].count("ERROR-") + text[end:].count("ERROR-")
        assert (truncate.failure_line(text, cuts, text) > 0) == (in_view < 40), (shift, in_view)
        moved += bool(re.search(r"db://user:\n?…|\n@host", shown))
    assert moved  # some of these cuts would have split the password


def test_only_text_the_cut_takes_counts() -> None:
    text = "ok\n" * 40 + "FAILED a\n" + "ok\n" * 40
    at = text.index("FAILED")
    for start, end, line in [(at + 6, 200, 0), (0, at, 0), (at + 3, 200, 41), (0, at + 3, 41)]:
        assert truncate.failure_line(text, [(start, end)], text) == line


@pytest.mark.parametrize("unit", ["ok\n", " ", "\r", "Error", "error", "rror[", "1 e", "error\x1b[0m", "npm "])
def test_a_large_output_is_searched_quickly_and_a_larger_one_not(unit) -> None:
    text = unit * (truncate._FAILURE_SCAN_MAX // len(unit) - 9) + "\nFAILED"
    began = time.perf_counter()
    assert truncate.failure_line(text, [(9, len(text))], truncate.bounded_full_stdout(text)) > 0
    # 0.2 s at worst here; the time is the cell's own.
    assert time.perf_counter() - began < 3
    assert truncate.failure_line(text + "\n" * 99, [(9, len(text))], "") == 0

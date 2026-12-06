"""Kernel hygiene fixes from the six-session code-mode audit.

The audit found ResultRef defeated in every session it looked at, and the
kernel's stdout handling amplifying the damage. Three behaviours are pinned
here:

- **Ref recovery.** Every ResultRef is filed in the namespace's ``_refs`` under
  a short id its ``repr`` prints, so a handle the cell dropped is recovered
  with ``_refs[7]`` instead of a re-run; the previous cell's displayed value
  stays bound to ``_``.
- **Fair-share stdout.** The cap is divided across the cell's prints instead of
  tail-dropped, so the summary a model prints *last* still arrives — and the
  notice names what was lost.
- **Committed-call manifest.** A cell that dies mid-way reports the calls that
  already landed, so completed Edits are not re-issued.
"""

import re

import pytest

from fluid.codemode.kernel import HostReply
from fluid.codemode.subprocess_kernel import KernelConfig, SubprocessKernel
from fluid.codemode.truncate import fair_share_stdout
from fluid.codemode.vfs import RefRegistry, ResultRef

# ── pure policy: fair-share stdout ────────────────────────────────────────


def test_fair_share_keeps_a_piece_of_every_print() -> None:
    # 13 prints, the last two the heaviest — a tail-drop loses exactly them.
    segments = [f"print-{i}:" + ("x" * 1000) + "\n" for i in range(11)]
    segments.append("print-11:" + ("y" * 48_000) + "\n")
    segments.append("print-12:" + ("z" * 31_000) + "\n")
    total = sum(len(s) for s in segments)

    out = fair_share_stdout(segments, 16_384)

    # Something from every print survived, the last ones included.
    for i in range(13):
        assert f"print-{i}:" in out
    assert "yyy" in out and "zzz" in out
    # The notice names the totals and the two heaviest drops by print number.
    assert f"of {total} chars across 13 prints" in out
    assert "heaviest drops: print 12 (-" in out  # biggest loser named first
    assert "print 13 (-" in out
    # Payload stays inside the cap (the closing notice is metadata on top).
    payload, notice = out.rsplit("\n", 1)
    assert notice.startswith("…[stdout truncated:")
    assert len(payload) <= 16_384


def test_fair_share_small_prints_survive_whole() -> None:
    # One greedy print must not starve the eleven small ones: max-min fairness
    # gives the shorts their full length and the surplus to the hog.
    segments = ["tiny\n"] * 11 + ["H" * 50_000 + "\n"]
    out = fair_share_stdout(segments, 4_000)
    assert out.count("tiny") == 11
    assert "across 12 prints" in out


_CUT_MARKER = re.compile(r"…\[([\d,]+) lines cut, ([\d,]+) chars\]…")


def test_many_prints_show_first_and_last_lines_with_one_counted_marker() -> None:
    # #1687: 1,202 prints left each a few chars, and the cell came back as
    # 1,202 lines of bare "…" with neither the first nor the last line.
    segments = ["FIRST-LINE\n"]
    segments += [f"cell stdout line {i} {'x' * 20}\n" for i in range(1200)]
    segments.append("CELL-LAST-LINE\n")
    cap = 8_000

    out = fair_share_stdout(segments, cap)
    payload, notice = out.rsplit("\n", 1)

    assert len(payload) <= cap
    assert payload.startswith("FIRST-LINE\ncell stdout line 0 ")
    assert payload.endswith("cell stdout line 1199 " + "x" * 20 + "\nCELL-LAST-LINE")
    # Exactly one elision, and it counts what it stands for.
    markers = _CUT_MARKER.findall(payload)
    assert len(markers) == 1
    shown = [line for line in payload.split("\n") if not _CUT_MARKER.fullmatch(line)]
    assert payload.count("…") == 2  # the marker's own pair, no bare "…" lines
    assert all(line + "\n" in segments for line in shown)  # verbatim lines
    cut_lines = int(markers[0][0].replace(",", ""))
    assert len(shown) + cut_lines == len(segments)
    cut_chars = int(markers[0][1].replace(",", ""))
    assert cut_chars == sum(map(len, segments)) - sum(len(line) + 1 for line in shown)
    # The budget is spent on text, not on markers.
    assert sum(len(line) + 1 for line in shown) > cap * 0.9
    assert notice.startswith("…[stdout truncated: kept ")
    assert "across 1202 prints" in notice
    assert f"first and last lines are shown and the {cut_lines:,} between them cut" in notice


@pytest.mark.parametrize("ending", ["\n", "\r\n\r\n"])
def test_a_long_final_line_arrives_whole_when_it_fits(ending: str) -> None:
    # The verdict leads the last line; a fixed tail share would cut its start.
    rows = [f"row {i} {'r' * 20}\n" for i in range(1_000)]
    last = "FAILED: " + "d" * 4_900 + ending
    segments = ["START\n", "L" * 6_000 + "\n", *rows, last]
    payload = fair_share_stdout(segments, 8_000).rsplit("\n", 1)[0]
    assert len(payload) <= 8_000
    assert payload.startswith("START\n" + "L" * 100)
    assert "\nFAILED: " + "d" * 4_900 in payload


# ── pure policy: ref threshold boundary ───────────────────────────────────


# ── pure policy: the registry itself ──────────────────────────────────────


def test_registry_keys_are_monotonic_and_bounded() -> None:
    registry = RefRegistry(max_entries=3)
    refs = [registry.register(ResultRef(f"payload-{i}")) for i in range(5)]
    assert [r.key for r in refs] == [1, 2, 3, 4, 5]
    assert registry.keys() == [3, 4, 5]  # FIFO eviction
    assert registry[5] == "payload-4"
    # An evicted key is never handed out again, and fails loudly.
    with pytest.raises(KeyError) as excinfo:
        registry[1]
    assert "no ResultRef #1" in str(excinfo.value)


# ── kernel behaviour (subprocess) ─────────────────────────────────────────


def _blob_source(name: str = "blob") -> dict[str, str]:
    return {
        name: (
            f"def {name}(**kwargs) -> str:\n"
            f"    return __host_call__('mcp__s__{name}', kwargs)\n"
        )
    }


async def _big_host(name: str, kwargs: dict) -> HostReply:
    return HostReply(result="X" * 20_000)


async def test_dropped_ref_is_recoverable_from_the_registry() -> None:
    kernel = SubprocessKernel(KernelConfig())
    await kernel.start()
    try:
        await kernel.set_vfs(_blob_source())
        # The classic audit shape: the cell prints the repr and binds nothing.
        first = await kernel.exec(
            "from tools.blob import blob\nprint(repr(blob()))",
            timeout=20, on_host_call=_big_host,
        )
        assert first.error is None
        assert "<ResultRef #1: 20000 bytes" in first.stdout
        # A later cell recovers the payload by the id the repr printed — no
        # second host call.
        second = await kernel.exec(
            "len(_refs[1]), _refs[1][:3]", timeout=20, on_host_call=_big_host
        )
        assert second.error is None
        assert second.value_repr == "(20000, 'XXX')"
        assert second.host_calls == 0
    finally:
        await kernel.stop()


# ── committed-call manifest (host side) ───────────────────────────────────


class _MiniLoop:
    """The minimal ``loop`` surface ``CodeModeSession.run_python`` reads."""

    def __init__(self, registry) -> None:
        from fluid.permissions.engine import PermissionEngine
        from fluid.tools.registry import ToolCtx

        self.registry = registry
        self.ctx = ToolCtx()
        self.hooks = None
        self.permissions = PermissionEngine("never_ask")
        self.events: list = []

    async def _emit(self, event) -> None:
        self.events.append(event)

    async def _await_permission(self, *a, **k):  # pragma: no cover - never asked
        return "allow", None, None


def _edit_registry():
    from fluid.tools.inproc import tool
    from fluid.tools.registry import ToolRegistry

    @tool("Read", "Read a file.",
          {"type": "object", "properties": {"file_path": {"type": "string"}},
           "required": ["file_path"]})
    async def read(args: dict) -> dict:
        return {"content": [{"type": "text", "text": f"body of {args['file_path']}"}]}

    @tool("Edit", "Edit a file.", risk="write",
          input_schema={"type": "object",
                        "properties": {"file_path": {"type": "string"}},
                        "required": ["file_path"]})
    async def edit(args: dict) -> dict:
        if args["file_path"].endswith("missing.py"):
            return {"content": [{"type": "text", "text": "no such file"}],
                    "is_error": True}
        return {"content": [{"type": "text", "text": f"edited {args['file_path']}"}]}

    return _as_builtins(ToolRegistry(), [read, edit])


def _as_builtins(registry, tools):
    """Round 9: in-process server errors are soft results in code mode, so
    the deliberately failing Edit below is registered as a BUILTIN, whose
    error still aborts the cell (what the manifest is for)."""
    from fluid.tools.registry import ToolOutcome, ToolSpec

    for t in tools:
        async def handler(input, ctx, _fn=t.handler):
            raw = await _fn(input)
            text = "".join(
                part.get("text", "") for part in raw.get("content", [])
                if isinstance(part, dict)
            )
            return ToolOutcome(text=text, is_error=bool(raw.get("is_error") or raw.get("isError")))
        registry.register_builtin(
            ToolSpec(name=t.name, description=t.description,
                     input_schema=t.input_schema, risk=t.risk),
            handler,
        )
    return registry


async def test_error_cell_reports_the_calls_that_already_landed() -> None:
    from fluid.codemode.session import CodeModeSession

    registry = _edit_registry()
    session = CodeModeSession(registry)
    loop = _MiniLoop(registry)
    code = (
        "from tools import Read, Edit\n"
        "Read(file_path='a.py')\n"
        "Edit(file_path='a.py')\n"
        "Edit(file_path='b.py')\n"
        "Edit(file_path='missing.py')\n"   # raises ToolError; the cell aborts
        "print('never reached')\n"
    )
    try:
        outcome = await session.run_python(
            sid="s1", turn_id="t1", input={"code": code, "timeout": 30}, loop=loop
        )
    finally:
        await session.aclose()

    assert outcome.is_error
    assert "never reached" not in outcome.text
    manifest = next(
        line for line in outcome.text.splitlines()
        if line.startswith("calls completed before the error:")
    )
    # Ordered, named by target, with the failure that ended the cell last.
    assert "1. Read(a.py) ok" in manifest
    assert "2. Edit(a.py) ok" in manifest
    assert "3. Edit(b.py) ok" in manifest
    assert "4. Edit(missing.py) FAILED" in manifest
    assert manifest.index("1. Read") < manifest.index("2. Edit")
    assert "already applied to disk; do not re-issue them" in manifest


def test_fair_share_payload_never_exceeds_the_cap() -> None:
    # Thousands of prints with shares below two characters: an ellipsis per
    # print used to push the payload to 2.4x the cap.
    segments = [f"line {i}\n" for i in range(20_000)]
    cap = 16_384
    out = fair_share_stdout(segments, cap)
    payload = out.rsplit("\n", 1)[0]  # everything before the closing notice
    assert len(payload) <= cap
    assert "across 20000 prints" in out
    assert payload.startswith("line 0\n") and payload.endswith("line 19999")
    assert len(_CUT_MARKER.findall(payload)) == 1  # the drop is still visible

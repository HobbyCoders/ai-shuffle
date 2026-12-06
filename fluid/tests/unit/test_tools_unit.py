"""M2 unit tests — registry/inproc, Edit discipline, permissions, hooks."""

import sys
from pathlib import Path

from fluid.permissions.engine import PermissionEngine
from fluid.permissions.rules import Rule, evaluate_rules
from fluid.tools.builtins import register_builtins
from fluid.tools.inproc import create_inproc_server, tool
from fluid.tools.registry import ToolCtx, ToolRegistry, ToolSpec


async def test_inproc_server_naming_and_dispatch() -> None:
    @tool("hello", "Say hi", {"type": "object", "properties": {"name": {"type": "string"}}})
    async def hello(args: dict) -> dict:
        return {"content": [{"type": "text", "text": f"hi {args['name']}"}]}

    registry = ToolRegistry()
    registry.register_inproc(create_inproc_server("srv", [hello]))
    assert registry.get("mcp__srv__hello") is not None
    assert [s.name for s in registry.list_tools()] == ["mcp__srv__hello"]

    out = await registry.dispatch("mcp__srv__hello", {"name": "fluid"}, ToolCtx())
    assert out.text == "hi fluid"
    assert not out.is_error


async def test_edit_read_before_write_and_uniqueness(tmp_path) -> None:
    f = tmp_path / "code.py"
    f.write_text("x = 1\ny = 1\nz = 2\n")
    registry = ToolRegistry()
    register_builtins(registry)
    ctx = ToolCtx(cwd=str(tmp_path))

    # Edit before Read → refused.
    out = await registry.dispatch("Edit", {"file_path": str(f), "old_string": "z = 2", "new_string": "z = 3"}, ctx)
    assert out.is_error and "must Read" in out.text

    await registry.dispatch("Read", {"file_path": str(f)}, ctx)

    # Non-unique old_string without replace_all → refused.
    out = await registry.dispatch("Edit", {"file_path": str(f), "old_string": "= 1", "new_string": "= 9"}, ctx)
    assert out.is_error and "not unique" in out.text

    # replace_all succeeds.
    out = await registry.dispatch(
        "Edit", {"file_path": str(f), "old_string": "= 1", "new_string": "= 9", "replace_all": True}, ctx
    )
    assert not out.is_error
    assert f.read_text() == "x = 9\ny = 9\nz = 2\n"

    # Unique edit succeeds.
    out = await registry.dispatch("Edit", {"file_path": str(f), "old_string": "z = 2", "new_string": "z = 3"}, ctx)
    assert not out.is_error and f.read_text().endswith("z = 3\n")


def test_permission_policies() -> None:
    safe = ToolSpec(name="Read", description="", input_schema={}, risk="safe")
    write = ToolSpec(name="Edit", description="", input_schema={}, risk="write")

    assert PermissionEngine("never_ask").evaluate(write, {}) == "allow"
    assert PermissionEngine("always_ask").evaluate(safe, {}) == "ask"
    on_write = PermissionEngine("on_write")
    assert on_write.evaluate(safe, {}) == "allow"
    assert on_write.evaluate(write, {}) == "ask"


def test_rules_last_match_wins_and_input_globs() -> None:
    rules = [
        Rule(tool="*", decision="allow"),
        Rule(tool="Bash", decision="ask"),
        Rule(tool="Bash", decision="deny", input_globs={"command": "rm *"}),
    ]
    assert evaluate_rules(rules, "Read", {}) == "allow"
    assert evaluate_rules(rules, "Bash", {"command": "ls"}) == "ask"
    assert evaluate_rules(rules, "Bash", {"command": "rm -rf /"}) == "deny"


def test_doom_loop_forces_ask_after_three() -> None:
    engine = PermissionEngine("never_ask")
    call = ("Bash", {"command": "flaky"})
    assert engine.note_execution(*call) is False  # 1
    assert engine.note_execution(*call) is False  # 2
    assert engine.note_execution(*call) is True   # 3 → force ask, then reset
    assert engine.note_execution(*call) is False  # streak reset
    # a distinct call resets the streak immediately
    assert engine.note_execution("Bash", {"command": "other"}) is False


def test_doom_loop_threshold_can_be_raised_per_tool_but_never_lowered() -> None:
    def threshold_for(name: str) -> int | None:
        return {"mcp__screen__key": 5, "Bash": 1}.get(name)

    engine = PermissionEngine("never_ask", doom_loop_threshold_for=threshold_for)
    key = ("mcp__screen__key", {"text": "Tab"})
    assert [engine.note_execution(*key) for _ in range(5)] == [False] * 4 + [True]
    # An override below the default does not weaken the guard.
    bash = ("Bash", {"command": "flaky"})
    assert [engine.note_execution(*bash) for _ in range(3)] == [False, False, True]


# --- Grep / Glob: bounded walks, error surfacing --------------------------


def _tree(tmp_path):
    """A small repo-shaped tree with one needle in a pruned directory."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("alpha needle here\nplain\n")
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg" / "index.js").write_text("needle in deps\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "COMMIT_EDITMSG").write_text("needle in git\n")
    return tmp_path


async def test_grep_fallback_prunes_heavy_directories(tmp_path, monkeypatch) -> None:
    from fluid.tools.builtins import grep as grep_mod

    monkeypatch.setattr(grep_mod.shutil, "which", lambda _name: None)

    _tree(tmp_path)
    registry = ToolRegistry()
    register_builtins(registry)
    out = await registry.dispatch("Grep", {"pattern": "needle"}, ToolCtx(cwd=str(tmp_path)))

    assert not out.is_error
    assert out.text.startswith("searched via python-fallback under ")
    assert "app.py" in out.text
    assert "node_modules" not in out.text
    assert "COMMIT_EDITMSG" not in out.text


async def test_grep_fallback_skips_binary_files(tmp_path, monkeypatch) -> None:
    from fluid.tools.builtins import grep as grep_mod

    monkeypatch.setattr(grep_mod.shutil, "which", lambda _name: None)

    (tmp_path / "text.txt").write_text("needle\n")
    (tmp_path / "blob.bin").write_bytes(b"needle\x00\x01\x02more needle\n")

    registry = ToolRegistry()
    register_builtins(registry)
    out = await registry.dispatch("Grep", {"pattern": "needle"}, ToolCtx(cwd=str(tmp_path)))

    assert "text.txt" in out.text
    assert "blob.bin" not in out.text


def _spill_ctx(tmp_path) -> ToolCtx:
    return ToolCtx(cwd=str(tmp_path), session_id="s1",
                   extra={"harness_state_root": tmp_path / "state"})


def _full_output(text: str) -> str:
    """The spilled full output when the result was cut, else ``text``."""
    import re
    from pathlib import Path

    match = re.search(r"saved to (.+?\.txt)", text)
    return Path(match.group(1)).read_text(encoding="utf-8") if match else text


async def test_grep_fallback_caps_matches_and_marks_truncation(tmp_path, monkeypatch) -> None:
    from fluid.tools.builtins import grep as grep_mod

    monkeypatch.setattr(grep_mod.shutil, "which", lambda _name: None)

    (tmp_path / "many.txt").write_text("needle\n" * 500)
    # A second file that would also match: the cap must stop before reaching it.
    (tmp_path / "zzz_later.txt").write_text("needle\n")

    registry = ToolRegistry()
    register_builtins(registry)
    out = await registry.dispatch("Grep", {"pattern": "needle"}, _spill_ctx(tmp_path))

    hits = [ln for ln in _full_output(out.text).splitlines() if ln.endswith(":needle")]
    assert len(hits) == grep_mod.MAX_MATCHES
    assert (
        f"[search truncated: match cap {grep_mod.MAX_MATCHES} reached — "
        "pass a higher limit or narrow the pattern]"
    ) in out.text
    assert "zzz_later.txt" not in out.text


async def test_grep_fallback_honours_glob_filter(tmp_path, monkeypatch) -> None:
    from fluid.tools.builtins import grep as grep_mod

    monkeypatch.setattr(grep_mod.shutil, "which", lambda _name: None)
    (tmp_path / "a.py").write_text("needle\n")
    (tmp_path / "a.md").write_text("needle\n")

    registry = ToolRegistry()
    register_builtins(registry)
    out = await registry.dispatch(
        "Grep", {"pattern": "needle", "glob": "*.py"}, ToolCtx(cwd=str(tmp_path))
    )
    assert "a.py" in out.text and "a.md" not in out.text


def _FakeProc(returncode: int, stdout: bytes = b"", stderr: bytes = b""):
    from tests.unit.test_grep_engine_edges import FakeRgProc

    return FakeRgProc(returncode, stdout, stderr)


async def test_grep_rg_error_is_surfaced_and_args_are_safe(tmp_path, monkeypatch) -> None:
    import asyncio as _asyncio

    from fluid.tools.builtins import grep as grep_mod

    monkeypatch.setattr(grep_mod.shutil, "which", lambda _name: "/usr/bin/rg")
    captured: list[str] = []

    async def fake_exec(*args, **kwargs):
        captured.extend(args)
        return _FakeProc(2, b"", b"regex parse error: unclosed group")

    monkeypatch.setattr(_asyncio, "create_subprocess_exec", fake_exec)

    registry = ToolRegistry()
    register_builtins(registry)
    out = await registry.dispatch(
        "Grep", {"pattern": "-foo(", "no_ignore": True}, ToolCtx(cwd=str(tmp_path))
    )

    assert out.is_error
    assert "rg error: regex parse error" in out.text
    assert "searched via rg under" in out.text
    # `--` guards a pattern that starts with '-'; -uu comes from no_ignore.
    assert captured[captured.index("--") + 1] == "-foo("
    assert "-uu" in captured
    assert "--max-count" in captured and "--max-filesize" in captured


async def test_grep_rg_limit_is_global_across_files(tmp_path, monkeypatch) -> None:
    """``--max-count`` is per-file; the cap the model asked for is global."""
    import asyncio as _asyncio

    from fluid.tools.builtins import grep as grep_mod

    monkeypatch.setattr(grep_mod.shutil, "which", lambda _name: "/usr/bin/rg")
    captured: list[str] = []
    # Two files, two matches each: rg honoured --max-count per file, so four
    # lines come back even though the caller asked for three in total.
    stdout = b"".join(
        f"/repo/{name}\x00{n}:needle\n".encode() for name in ("a.py", "b.py") for n in (1, 2)
    )

    async def fake_exec(*args, **kwargs):
        captured.extend(args)
        return _FakeProc(0, stdout, b"")

    monkeypatch.setattr(_asyncio, "create_subprocess_exec", fake_exec)

    registry = ToolRegistry()
    register_builtins(registry)
    out = await registry.dispatch(
        "Grep", {"pattern": "needle", "limit": 3}, ToolCtx(cwd=str(tmp_path))
    )

    assert not out.is_error
    hits = [ln for ln in out.text.splitlines() if ln.endswith(":needle")]
    assert len(hits) == 3
    assert (
        "[search truncated: match cap 3 reached — pass a higher limit or narrow "
        "the pattern]" in out.text
    )
    # The per-file bound is still handed to rg, set from the same limit.
    assert captured[captured.index("--max-count") + 1] == "3"


async def test_grep_rg_no_matches_is_not_an_error(tmp_path, monkeypatch) -> None:
    import asyncio as _asyncio

    from fluid.tools.builtins import grep as grep_mod

    monkeypatch.setattr(grep_mod.shutil, "which", lambda _name: "/usr/bin/rg")

    async def fake_exec(*args, **kwargs):
        return _FakeProc(1, b"", b"")

    monkeypatch.setattr(_asyncio, "create_subprocess_exec", fake_exec)

    registry = ToolRegistry()
    register_builtins(registry)
    out = await registry.dispatch("Grep", {"pattern": "zzz"}, ToolCtx(cwd=str(tmp_path)))
    assert not out.is_error and "(no matches)" in out.text


async def test_glob_matches_and_prunes(tmp_path) -> None:
    _tree(tmp_path)
    (tmp_path / "src" / "notes.md").write_text("x")

    registry = ToolRegistry()
    register_builtins(registry)
    ctx = ToolCtx(cwd=str(tmp_path))

    out = await registry.dispatch("Glob", {"pattern": "**/*.py"}, ctx)
    assert not out.is_error
    assert "app.py" in out.text and "notes.md" not in out.text

    # Bare-name patterns match at any depth; pruned trees stay out entirely.
    out = await registry.dispatch("Glob", {"pattern": "*.js"}, ctx)
    assert "(no matches)" in out.text


async def test_glob_sorts_newest_first_before_capping(tmp_path) -> None:
    """The cap must keep the NEWEST files, not whichever the walk saw first."""
    import os

    names = [f"f{i:02d}.txt" for i in range(10)]
    for i, name in enumerate(names):
        path = tmp_path / name
        path.write_text("x")
        # f00 is oldest, f09 newest — the walk order (alphabetical) is the
        # reverse of the wanted order, so a sort-after-cap keeps the wrong set.
        os.utime(path, (1_700_000_000 + i * 60, 1_700_000_000 + i * 60))

    registry = ToolRegistry()
    register_builtins(registry)
    out = await registry.dispatch(
        "Glob", {"pattern": "*.txt", "limit": 3}, ToolCtx(cwd=str(tmp_path))
    )

    paths = [ln for ln in out.text.splitlines() if ln.endswith(".txt")]
    assert [Path(p).name for p in paths] == ["f09.txt", "f08.txt", "f07.txt"]
    assert (
        "[showing newest 3 of 10 matched files — "
        "pass a higher limit or narrow the pattern]"
    ) in out.text


async def test_edit_tolerates_uniform_extra_indent(tmp_path) -> None:
    f = tmp_path / "tabbed.py"
    f.write_text("def f():\n\ta = 1\n\tb = 2\n")
    registry = ToolRegistry()
    register_builtins(registry)
    ctx = ToolCtx(cwd=str(tmp_path))
    await registry.dispatch("Read", {"file_path": str(f)}, ctx)

    # Every old_string line carries one tab too many (Read's lineno separator).
    out = await registry.dispatch(
        "Edit",
        {
            "file_path": str(f),
            "old_string": "\t\ta = 1\n\t\tb = 2",
            "new_string": "\t\ta = 9\n\t\tb = 8",
        },
        ctx,
    )
    assert not out.is_error, out.text
    # The repair note leads the result — it is corrective pressure, not an aside.
    assert out.text.startswith("NOTE: old_string did not match")
    assert f.read_text() == "def f():\n\ta = 9\n\tb = 8\n"


async def test_edit_tolerates_copied_line_prefix(tmp_path) -> None:
    f = tmp_path / "code.py"
    f.write_text("x = 1\ny = 1\nz = 2\nw = 3\n")
    registry = ToolRegistry()
    register_builtins(registry)
    ctx = ToolCtx(cwd=str(tmp_path))
    await registry.dispatch("Read", {"file_path": str(f)}, ctx)

    out = await registry.dispatch(
        "Edit",
        {"file_path": str(f), "old_string": "3\tz = 2\n4\tw = 3", "new_string": "z = 5\nw = 6"},
        ctx,
    )
    assert not out.is_error, out.text
    assert out.text.startswith("NOTE: old_string did not match")
    assert f.read_text() == "x = 1\ny = 1\nz = 5\nw = 6\n"


async def test_edit_indent_mismatch_error_explains(tmp_path) -> None:
    f = tmp_path / "tabbed.py"
    f.write_text("\ta = 1\n\tb = 2\n")
    registry = ToolRegistry()
    register_builtins(registry)
    ctx = ToolCtx(cwd=str(tmp_path))
    await registry.dispatch("Read", {"file_path": str(f)}, ctx)

    # Inconsistent drift: first line gains a tab, second does not.
    out = await registry.dispatch(
        "Edit",
        {"file_path": str(f), "old_string": "\t\ta = 1\n\tb = 2", "new_string": "\t\ta = 9\n\tb = 8"},
        ctx,
    )
    assert out.is_error
    # Names the indentation difference in the model's terms, and quotes the
    # file's own text back so the retry needs no second Read.
    assert "indentation" in out.text
    assert "the file has 1 tab, your old_string has 2 tabs" in out.text
    assert "<<<FILE\n\ta = 1\n\tb = 2\n>>>" in out.text
    assert f.read_text() == "\ta = 1\n\tb = 2\n"


async def test_edit_preserves_crlf(tmp_path) -> None:
    f = tmp_path / "crlf.py"
    f.write_bytes(b"def f():\r\n\ta = 1\r\n\tb = 2\r\n")
    registry = ToolRegistry()
    register_builtins(registry)
    ctx = ToolCtx(cwd=str(tmp_path))
    await registry.dispatch("Read", {"file_path": str(f)}, ctx)

    out = await registry.dispatch(
        "Edit",
        {
            "file_path": str(f),
            "old_string": "\t\ta = 1\n\t\tb = 2",
            "new_string": "\t\ta = 9\n\t\tb = 8",
        },
        ctx,
    )
    assert not out.is_error, out.text
    assert f.read_bytes() == b"def f():\r\n\ta = 9\r\n\tb = 8\r\n"


async def test_bash_strips_ansi(tmp_path) -> None:
    registry = ToolRegistry()
    register_builtins(registry)
    code = "import sys; sys.stdout.write('\x1b[31mred\x1b[0m plain')"
    out = await registry.dispatch(
        "Bash", {"command": f'"{sys.executable}" -c "{code}"'}, ToolCtx(cwd=str(tmp_path))
    )
    assert not out.is_error, out.text
    assert "\x1b" not in out.text
    assert "red plain" in out.text.splitlines()
    assert out.text.startswith('<untrusted-tool-result source="Bash stdout/stderr">')
    assert out.text.endswith('</untrusted-tool-result>\n[exit code 0]')

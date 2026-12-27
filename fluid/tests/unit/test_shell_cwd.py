"""The ``cwd`` of a Bash or Monitor call is one folder for the check and the run.

A host serves many sessions from one process, so a relative ``cwd`` must start
from the session's folder. It started from the process's own, which for an
installed app is its install folder: ``npm ci`` with ``cwd="frontend"``
replaced the app's dependencies (#2336). Every test here runs with the process
in another folder that has the same subfolders.
"""

from __future__ import annotations

import asyncio
import itertools
import ntpath
import os
import random
import sys
from dataclasses import replace
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest
from fluid.cli.host import CliHost
from fluid.permissions.engine import PermissionEngine
from fluid.permissions.rules import Rule, evaluate_rules, pattern_matches
from fluid.tools import bash_file_guard
from fluid.tools import shell as shell_mod
from fluid.tools.builtins import read
from fluid.tools.builtins.bash import SPEC as BASH_SPEC
from fluid.tools.builtins.bash import handler as bash_handler
from fluid.tools.registry import ToolCtx, ToolOutcome, ToolRegistry
from fluid.tools.shell import cwd_problem, shell_cwd

PRINT_CWD = f'"{sys.executable}" -c "import os; print(os.getcwd())"'


@pytest.fixture
def folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The session's checkout, and the process's own folder shaped like it."""
    checkout, install = tmp_path / "checkout", tmp_path / "install"
    for root in (checkout, install):
        (root / "frontend").mkdir(parents=True)
    monkeypatch.chdir(install)
    return SimpleNamespace(checkout=checkout, install=install)


async def _bash(command: str, session: Path, cwd: str | None) -> ToolOutcome:
    call = {"command": command} | ({} if cwd is None else {"cwd": cwd})
    return await bash_handler(call, ToolCtx(cwd=str(session)))


async def _monitor(command: str, session: Path, cwd: str | None) -> ToolOutcome:
    """The CLI host's Monitor, waited for: its output or its refusal."""
    host = CliHost(config=None, store=None)
    call = {"command": command} | ({} if cwd is None else {"cwd": cwd})
    started = await host.monitor_spawn(call, ToolCtx(cwd=str(session)))
    if isinstance(started, ToolOutcome):
        assert host.workers == {}
        return started
    worker = host.workers[started.task_id]
    await asyncio.wait_for(worker.task, 30)
    return ToolOutcome(text=worker.output())


TOOLS = pytest.mark.parametrize("run", [_bash, _monitor], ids=["Bash", "Monitor"])


@TOOLS
@pytest.mark.parametrize("case", ["omitted", "relative", "absolute", "dot", "parent"])
async def test_the_command_starts_in_the_folder_the_call_names(folders, run, case) -> None:
    session, cwd, expected = {
        "omitted": (folders.checkout, None, folders.checkout),
        "relative": (folders.checkout, "frontend", folders.checkout / "frontend"),
        "absolute": (folders.checkout, str(folders.install), folders.install),
        "dot": (folders.checkout, ".", folders.checkout),
        "parent": (folders.checkout / "frontend", "..", folders.checkout),
    }[case]
    out = await run(PRINT_CWD, session, cwd)
    assert not out.is_error, out.text
    assert os.path.realpath(out.text.strip()) == os.path.realpath(expected)


@TOOLS
@pytest.mark.parametrize("cwd", ["only-in-install", "~", "~/frontend", "$HOME"])
async def test_a_relative_folder_that_is_missing_runs_nothing(folders, run, cwd) -> None:
    (folders.install / "only-in-install").mkdir()
    out = await run("echo ran > proof.txt", folders.checkout, cwd)
    assert out.is_error
    assert "Nothing was run" in out.text and str(folders.checkout / cwd) in out.text
    assert list(folders.checkout.parent.rglob("proof.txt")) == []


@TOOLS
@pytest.mark.parametrize("cwd", [
    "missing/..", "missing/../frontend", "notes.txt/..", "notes.txt", "frontend/../missing/../frontend",
    "file-link/..", "dangling/..", "closed/..",
])
async def test_every_part_of_a_relative_cwd_must_be_a_folder(folders, run, requires_symlinks, cwd) -> None:
    """``..`` must not make up for a part that no shell could enter."""
    root = folders.checkout
    (root / "notes.txt").touch()
    (root / "file-link").symlink_to(root / "notes.txt")
    (root / "dangling").symlink_to(root / "nowhere", target_is_directory=True)
    if cwd.startswith("closed"):
        if os.name == "nt" or os.geteuid() == 0:
            pytest.skip("needs a folder this user cannot enter")
        (root / "closed").mkdir(mode=0)
    out = await run("echo ran > proof.txt", root, cwd)
    assert out.is_error and "Nothing was run" in out.text
    assert not (root / "proof.txt").exists() and not (root / "frontend" / "proof.txt").exists()


@TOOLS
async def test_parents_stop_at_the_root(folders, run) -> None:
    root = Path(folders.checkout.anchor)
    out = await run(PRINT_CWD, folders.checkout, "/".join([".."] * 40))
    assert Path(out.text.strip()) == root
    out = await run(PRINT_CWD, root, os.path.relpath(folders.checkout, root))
    assert os.path.realpath(out.text.strip()) == os.path.realpath(folders.checkout)


@TOOLS
async def test_a_relative_cwd_without_a_session_folder_is_refused(folders, run) -> None:
    out = await run(PRINT_CWD, "", "frontend")
    assert out.is_error and "Pass an absolute path" in out.text


@TOOLS
async def test_parent_of_a_link_is_the_folder_the_system_opens(folders, run, requires_symlinks) -> None:
    """``link/..`` is the target's parent on POSIX. Windows collapses it by
    name first, so there it is the folder that holds the link."""
    target = folders.install / "elsewhere" / "deep"
    target.mkdir(parents=True)
    (folders.checkout / "link").symlink_to(target, target_is_directory=True)
    expected = os.path.realpath(folders.checkout if os.name == "nt" else target.parent)
    # What the system does with the same path, without this module's help.
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import os; print(os.getcwd())",
        cwd=os.path.join(folders.checkout, "link", ".."), stdout=asyncio.subprocess.PIPE)
    opened = (await process.communicate())[0].decode().strip()
    assert os.path.realpath(opened) == expected
    out = await run(PRINT_CWD, folders.checkout, "link/..")
    assert os.path.realpath(out.text.strip()) == expected
    assert shell_cwd("link/..", str(folders.checkout)) == expected


def test_windows_paths_never_lean_on_the_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shell_mod, "PurePath", PureWindowsPath)
    monkeypatch.setattr(shell_mod, "os", SimpleNamespace(
        path=ntpath, fspath=os.fspath, PathLike=os.PathLike))
    monkeypatch.setattr(ntpath, "isdir", lambda path: "missing" not in path)
    session = "D:\\work\\repo"
    assert shell_cwd("frontend/src", session) == "D:\\work\\repo\\frontend\\src"
    assert shell_cwd("..\\other", session) == "D:\\work\\other"
    for absolute in ("C:\\other", "C:/other", "\\\\server\\share\\x"):
        assert shell_cwd(absolute, session) == absolute
    # Rooted without a drive: the session's drive, not the process's.
    assert shell_cwd("\\other", session) == "D:\\other"
    # Relative to a drive's current folder, which is process state.
    assert shell_cwd("C:sub", session) is None
    assert shell_cwd("D:sub", session) is None
    # Windows collapses ``missing\\..`` before it looks, so the parts are checked.
    assert shell_cwd("missing\\..", session) is None


# ── The permission check reads the same folder ──


def _decision(command: str, cwd: str, session: Path) -> str:
    return PermissionEngine("on_write").decide(
        BASH_SPEC, {"command": command, "cwd": cwd}, cwd=str(session)).decision


def test_a_relative_cwd_is_rated_where_the_command_runs(folders, requires_symlinks) -> None:
    """A harmless folder of that name under the process must not vouch for the
    session's one, nor the other way round."""
    secrets = folders.checkout.parent / ".aws"
    secrets.mkdir()
    (folders.checkout / "conf").symlink_to(secrets, target_is_directory=True)
    (folders.install / "conf").mkdir()
    assert _decision("cat credentials", "conf", folders.checkout) == "ask"
    assert _decision("cat credentials", "conf", folders.install) == "allow"
    if os.name == "nt":
        return  # Windows drops the padding below from the name itself
    # Padding is part of the name for the kernel, so it is for the check.
    (folders.checkout / "conf ").symlink_to(secrets, target_is_directory=True)
    (folders.checkout / "conf").unlink()
    (folders.checkout / "conf").mkdir()
    assert _decision("cat credentials", "conf ", folders.checkout) == "ask"


def test_a_folder_the_check_cannot_place_asks(folders) -> None:
    engine = PermissionEngine("on_write")
    call = {"command": "ls", "cwd": "frontend"}
    assert engine.decide(BASH_SPEC, call).decision == "ask"
    assert engine.decide(BASH_SPEC, call, cwd=str(folders.checkout)).decision == "allow"


def test_the_file_guard_asks_the_rules_about_the_file_the_command_opens(folders) -> None:
    """A denied Read is not suggested in place of the command."""
    registry = ToolRegistry()
    registry.register_builtin(read.SPEC, read.handler)
    denied = str(folders.checkout / "frontend" / "private.txt")
    permissions = PermissionEngine("on_write", rules=[
        Rule(tool="Read", decision="deny", input_globs={"file_path": denied})])
    ctx = ToolCtx(cwd=str(folders.checkout))

    def guard(cwd: str) -> str | None:
        return bash_file_guard.guard_input(
            "Bash", {"command": "cat private.txt", "cwd": cwd}, registry, ctx, permissions=permissions)

    assert guard("frontend") is None
    assert "Use Read" in guard(".")


def test_the_file_guard_follows_a_linked_folder_before_its_parent(folders, requires_symlinks) -> None:
    """``cat ../private.txt`` in a linked folder opens the target's neighbour,
    or on Windows, as the Read it stands for does, the link's."""
    target = folders.install / "sub"
    target.mkdir()
    (folders.checkout / "link").symlink_to(target, target_is_directory=True)
    registry = ToolRegistry()
    registry.register_builtin(read.SPEC, read.handler)
    ctx = ToolCtx(cwd=str(folders.checkout))

    def guard(denied: Path, cwd: str) -> str | None:
        permissions = PermissionEngine("on_write", rules=[
            Rule(tool="Read", decision="deny", input_globs={"file_path": str(denied)})])
        return bash_file_guard.guard_input(
            "Bash", {"command": "cat ../private.txt", "cwd": cwd}, registry, ctx, permissions=permissions)

    holder = folders.checkout if os.name == "nt" else folders.install
    opened = Path(os.path.realpath(holder)) / "private.txt"
    for cwd in ("link", str(folders.checkout / "link")):
        assert guard(opened, cwd) is None
        assert "Use Read" in guard(folders.install / "other.txt", cwd)


@pytest.mark.parametrize("tool", ["Bash", "Monitor", "mcp__builtins__Monitor"])
@pytest.mark.parametrize("decision", ["deny", "ask"])
def test_a_rule_on_cwd_reaches_every_spelling_of_the_folder(folders, requires_symlinks, tool, decision) -> None:
    session = folders.checkout / "frontend"
    restricted = folders.checkout / "restricted"
    for folder in (restricted / "deep", session / "sub"):
        folder.mkdir(parents=True)
    (session / "link").symlink_to(restricted, target_is_directory=True)

    def matches(pattern: str, cwd: str | None, tool_glob: str = tool) -> bool:
        call = {"command": "ls"} | ({} if cwd is None else {"cwd": cwd})
        return Rule(tool=tool_glob, decision=decision, input_globs={"cwd": pattern}).matches(
            tool, call, cwd=str(session))

    for cwd in (str(restricted), "../restricted", "./../restricted/", "link", "sub/../../restricted",
                "link/deep/..", str(session / "link")):
        assert matches(str(restricted), cwd), cwd
    for cwd in ("sub", "..", ".", str(session), None):
        assert not matches(str(restricted), cwd), cwd
    # The relative spelling reaches the absolute call, and what matched still does.
    assert matches("sub", str(session / "sub"))
    assert matches("sub", "sub") and matches("s*", "sub") and matches("*", None) and matches("", None)
    assert matches("C:*", "C") and not matches("sub", "frontend/sub")


def test_an_allow_rule_on_cwd_covers_no_more_than_before(folders, requires_symlinks) -> None:
    (folders.checkout / "frontend" / "link").symlink_to(folders.install, target_is_directory=True)

    def allows(pattern: str, cwd: str) -> bool:
        return Rule(tool="Bash", decision="allow", input_globs={"cwd": pattern}).matches(
            "Bash", {"command": "ls", "cwd": cwd}, cwd=str(folders.checkout))

    frontend = str(folders.checkout / "frontend")
    assert allows(frontend, frontend) and allows("frontend", "frontend")
    assert not allows(frontend, "frontend")
    assert not allows("frontend", frontend)
    assert not allows(str(folders.install), "frontend/link")


def test_a_denied_cwd_is_denied_by_its_relative_spelling(folders) -> None:
    """The reported case: a read-only command, which no policy would stop."""
    engine = PermissionEngine("on_write", rules=[Rule(
        tool="Bash", decision="deny", input_globs={"cwd": str(folders.checkout / "frontend")})])
    for cwd, expected in ((str(folders.checkout / "frontend"), "deny"), ("frontend", "deny"), (".", "allow")):
        assert engine.decide(BASH_SPEC, {"command": "ls", "cwd": cwd},
                             cwd=str(folders.checkout)).decision == expected


@pytest.mark.parametrize("tool", ["Bash", "Monitor"])
def test_a_later_ask_loosens_a_deny_only_for_the_folder_it_names(folders, requires_symlinks, tool) -> None:
    """``link/..`` reads like the session's folder but starts in another one, so
    an ask written for the session's folder must not lift a broad deny there."""
    target = folders.install / "sub"
    target.mkdir()
    session = folders.checkout
    (session / "link").symlink_to(target, target_is_directory=True)
    (session / "same").symlink_to(session / "frontend", target_is_directory=True)

    def outcome(cwd: str, *rules: tuple[str, str | None]) -> str:
        spec = replace(BASH_SPEC, name=tool)
        return PermissionEngine("on_write", rules=[
            Rule(tool=tool, decision=decision, input_globs={} if glob is None else {"cwd": glob})
            for decision, glob in rules
        ]).decide(spec, {"command": "ls", "cwd": cwd}, cwd=str(session)).decision

    here, frontend, there = str(session), str(session / "frontend"), str(target)
    # Another folder than the one the ask names.
    for cwd in ("link", str(session / "link")):
        assert outcome(cwd, ("deny", None), ("ask", here)) == "deny"
        assert outcome(cwd, ("deny", None), ("ask", str(session / "link" / "x"))) == "deny"
        assert outcome(cwd, ("ask", None), ("deny", there)) == "deny"
    climbed = outcome("link/..", ("deny", None), ("ask", here))
    assert climbed == ("ask" if os.name == "nt" else "deny")
    if os.name != "nt":
        assert outcome(f"{session}/link/..", ("deny", None), ("ask", here)) == "deny"
        assert outcome("link/..", ("ask", None), ("deny", str(folders.install))) == "deny"
        assert outcome("link/..", ("ask", None), ("deny", here)) == "ask"
    # The same folder under another spelling: the last rule wins, as it does
    # for the absolute path.
    for cwd in ("frontend", "same", "frontend/../frontend", frontend):
        assert outcome(cwd, ("deny", None), ("ask", frontend)) == "ask"
        assert outcome(cwd, ("ask", None), ("deny", frontend)) == "deny"
        assert outcome(cwd, ("ask", frontend), ("deny", None)) == "deny"
        assert outcome(cwd, ("deny", frontend), ("ask", None)) == "ask"


@pytest.mark.parametrize("tool", ["Bash", "Monitor"])
def test_a_rule_on_a_sibling_folder_reaches_all_its_spellings(folders, requires_symlinks, tool) -> None:
    """Checkouts often lie side by side, so a rule may name ``../main``."""
    session, main = folders.checkout, folders.checkout.parent / "main"
    main.mkdir()
    (session / "link").symlink_to(main, target_is_directory=True)

    def verdict(cwd: str, *rules: tuple[str, str | None]) -> str | None:
        return evaluate_rules([
            Rule(tool=tool, decision=decision, input_globs={} if glob is None else {"cwd": glob})
            for decision, glob in rules
        ], tool, {"command": "ls", "cwd": cwd}, cwd=str(session))

    spellings = ("../main", "../main/", "../checkout/../main", "link", str(main), f"{main}/", str(session / "link"))
    for named in ("../main", str(main)):
        for cwd in spellings:
            assert verdict(cwd, ("allow", None), ("deny", named)) == "deny", (named, cwd)
            assert verdict(cwd, ("deny", None), ("ask", named)) == "ask", (named, cwd)
            assert verdict(cwd, ("ask", None), ("deny", named)) == "deny", (named, cwd)
            assert verdict(cwd, ("ask", named), ("deny", None)) == "deny", (named, cwd)
            assert verdict(cwd, ("deny", named), ("ask", None)) == "ask", (named, cwd)
            # An allow covers the written text and nothing else.
            assert verdict(cwd, ("deny", None), ("allow", named)) == ("allow" if cwd == named else "deny")
        for cwd in ("..", ".", "../install", "frontend"):
            assert verdict(cwd, ("allow", None), ("deny", named)) == "allow", (named, cwd)


def test_a_folder_on_another_drive_keeps_its_absolute_form(folders, monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows has no relative path between drives."""
    def no_relative_path(*_args: str) -> str:
        raise ValueError("path is on mount 'D:', start on mount 'C:'")

    monkeypatch.setattr(os.path, "relpath", no_relative_path)
    rule = Rule(tool="Bash", decision="deny", input_globs={"cwd": str(folders.checkout / "frontend")})
    assert rule.matches("Bash", {"command": "ls", "cwd": "frontend"}, cwd=str(folders.checkout))


def test_no_spelling_of_a_folder_is_judged_looser_than_another(folders, requires_symlinks) -> None:
    """Every ``cwd`` that starts in one folder gets the same verdict from any
    list of rules, or a stricter one.

    The exception is the match on the text as written, which rules on ``cwd``
    always had: an allow that matches this spelling, or a deny or ask whose
    pattern (``link``, ``../main/``) is not the folder's own path, absolute or
    from the session."""
    session, other = folders.checkout, folders.install
    for folder in (session / "a" / "b", other / "sub" / "deep"):
        folder.mkdir(parents=True)
    (session / "out").symlink_to(other / "sub", target_is_directory=True)
    (session / "in").symlink_to(session / "a" / "b", target_is_directory=True)
    (session / "a" / "up").symlink_to(session, target_is_directory=True)

    spellings: dict[str, set[str]] = {}
    parts = ("a", "b", "out", "in", "up", "sub", "deep", "install", "checkout", "..", ".")
    for size in (1, 2, 3):
        for chosen in itertools.product(parts, repeat=size):
            written = "/".join(chosen)
            try:
                os.chdir(os.path.join(session, written))
            except OSError:
                continue
            started = os.path.realpath(os.getcwd())
            same = spellings.setdefault(started, {started, f"{started}/"})
            same.add(os.path.join(session, written))
            # Windows opens ``missing/..``; the tools refuse it and run nothing.
            if cwd_problem(written, shell_cwd(written, str(session))) is None:
                same.update((written, f"{written}/"))
    os.chdir(other)
    real_session = os.path.realpath(session)
    names = {started: (started, os.path.relpath(started, real_session).replace("\\", "/")) for started in spellings}
    assert "../install" in names[os.path.realpath(other)] and len(spellings) >= 7

    globs = [None, "*", "a", "a/*", "a/b", "out", "in", "..", "../*", "../install", "../install/", "../install/*",
             "../install/sub", "../checkout", "*/sub", "sub", "a:*", "../install:*"]
    for folder in (*spellings, session / "out", session / "a" / "up"):
        globs += [str(folder), f"{folder}/*", f"{folder}:*"]
    strictness = {"allow": 0, "ask": 1, "deny": 2}
    rng = random.Random(2336)
    compared = 0
    for _ in range(1200):
        rules = [
            Rule(tool="Bash", decision=rng.choice(tuple(strictness)), input_globs={} if glob is None else {"cwd": glob})
            for glob in rng.choices(globs, k=rng.randint(1, 4))
        ]
        written_globs = [(rule.decision, glob) for rule in rules for glob in rule.input_globs.values()]
        started = rng.choice(sorted(spellings))
        engine = PermissionEngine("never_ask", rules=rules)
        verdicts = {}
        for cwd in {*rng.sample(sorted(spellings[started]), 5), *names[started]}:
            if any(decision != "allow" and pattern_matches(cwd, glob)
                   and not any(pattern_matches(name, glob) for name in names[started])
                   for decision, glob in written_globs):
                continue
            verdicts[cwd] = engine.decide(BASH_SPEC, {"command": "ls", "cwd": cwd}, cwd=str(session)).decision
        for cwd, got in verdicts.items():
            if any(decision == "allow" and pattern_matches(cwd, glob) for decision, glob in written_globs):
                continue
            for another, expected in verdicts.items():
                compared += 1
                assert strictness[got] >= strictness[expected], (cwd, another, rules)
    assert compared > 10_000

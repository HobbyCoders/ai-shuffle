"""Glob and Grep give the same answer whichever engine runs (issue #1620).

Glob lists files with ``rg --files`` when ripgrep is installed and with the
Python walk otherwise; Grep searches with rg or with the Python fallback. The
parity tests build one tree and compare the engines' output line for line,
which is what "the engine is an implementation detail" has to mean for a model
that reads these results. They need a real ripgrep and skip without one.

The early-exit tests pin the Grep stream: rg is stopped once the cap is proven
exceeded, without waiting for the rest of its output.
"""

from __future__ import annotations

import io
import os
import shutil
import time
from pathlib import Path

import pytest

from fluid.tools.builtins import _util
from fluid.tools.builtins import glob as glob_mod
from fluid.tools.builtins import grep as grep_mod
from fluid.tools.builtins._util import WalkState, list_rel_files, walk_files
from fluid.tools.registry import ToolCtx
from tests.unit.test_grep_engine_edges import FakeRgProc

RG = shutil.which("rg")
needs_rg = pytest.mark.skipif(RG is None, reason="ripgrep not installed")


def _write(root: Path, rel: str, data: bytes | str = b"needle here\n") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    return path


def _parity_tree(root: Path) -> None:
    """Everything the two engines could disagree about, in one tree."""
    # Plain sources, nested and anchored.
    _write(root, "app.py")
    _write(root, "README.md", "needle in the readme\n")
    _write(root, "src/a.py")
    _write(root, "src/b.ts", "const needle = 1;\n")
    _write(root, "src/deep/c.py", "no match on this line\nneedle twice\nneedle\n")
    _write(root, "docs/guide.md", "needle in the docs\n")
    _write(root, "docs/notes.txt", "nothing\n")
    _write(root, "with space/file name.py")
    _write(root, "ünïcode/naïve.py")
    # Hidden files and directories: listed by both (the walk has no hidden rule).
    _write(root, ".hidden.py")
    _write(root, ".config/settings.toml", "needle = true\n")
    # Ignore files are not honoured by Glob (the walk never read them) nor by
    # Grep under no_ignore.
    _write(root, ".gitignore", "*.log\ngenerated/\n")
    _write(root, ".ignore", "src/\n")
    _write(root, "debug.log", "needle in a log\n")
    _write(root, "generated/out.py")
    # Pruned directories, at the root and nested, and a FILE named like one.
    for rel in (
        "node_modules/pkg/index.js", ".git/config", "build/out.py",
        "src/__pycache__/a.cpython-312.pyc", "sub/dist/bundle.js",
        "sub/venv/lib/site.py", "packages/x/target/debug.rs",
    ):
        _write(root, rel)
    _write(root, "sub/build", "needle in a file called build\n")
    # Credential-pattern files: listed by Glob, withheld by Grep.
    _write(root, ".env", "API_TOKEN=needle-secret\n")
    _write(root, "keys/id_rsa", "needle-private-key\n")
    # Skipped by Grep in both engines: binary content and files over 2MB.
    _write(root, "blob.bin", b"needle\0\0\0")
    _write(root, "huge.txt", b"needle\n" + b"x" * (3 * 1024 * 1024))
    # Distinct mtimes so "newest first" has one right answer.
    base = time.time() - 10_000
    for i, path in enumerate(sorted(p for p in root.rglob("*") if p.is_file())):
        os.utime(path, (base + i, base + i))


GLOB_PATTERNS = [
    "*",
    "*.py",
    "**/*.py",
    "src/*.py",
    "src/**/*.py",
    "*.{md,txt}",
    "**/[ab]*.py",
    ".*",
    "**/.env",
    "!{src/**,docs/**}",
    "sub/*",
    "*.nope",
]


@needs_rg
@pytest.mark.parametrize("pattern", GLOB_PATTERNS)
def test_glob_engines_agree(tmp_path, pattern) -> None:
    _parity_tree(tmp_path)
    via_rg = glob_mod._glob(pattern, tmp_path, glob_mod.MAX_LIMIT, rg=RG).text
    via_walk = glob_mod._glob(pattern, tmp_path, glob_mod.MAX_LIMIT, rg=None).text
    assert via_rg == via_walk


def _walk_rels(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in walk_files(root))


def test_glob_falls_back_when_rg_cannot_start(tmp_path) -> None:
    _parity_tree(tmp_path)
    missing = str(tmp_path / "no-such-rg")
    assert sorted(list_rel_files(tmp_path, WalkState(), missing)) == _walk_rels(tmp_path)
    assert (
        glob_mod._glob("**/*.py", tmp_path, 50, rg=missing).text
        == glob_mod._glob("**/*.py", tmp_path, 50, rg=None).text
    )


class _ListingProc:
    """A finished ``rg --files`` with canned output, for subprocess.Popen."""

    def __init__(self, stdout: bytes, returncode: int) -> None:
        self.stdout = io.BytesIO(stdout)
        self._code = returncode
        self.killed = False

    def poll(self):
        return self._code

    def wait(self):
        return self._code

    def kill(self) -> None:  # pragma: no cover - only for a live process
        self.killed = True


def _rg_only(proc: _ListingProc):
    """A Popen stand-in: ``proc`` for rg, and no git (the link probe then
    falls back to its scandir pass over the real tmp tree)."""

    def fake_popen(args, **kwargs):
        if "--files" not in args:
            raise OSError("no git here")
        return proc

    return fake_popen


def test_rg_listing_error_with_nothing_listed_falls_back_to_the_walk(
    tmp_path, monkeypatch
) -> None:
    _write(tmp_path, "src/a.py")
    _write(tmp_path, "b.py")
    monkeypatch.setattr(
        _util.subprocess, "Popen", _rg_only(_ListingProc(b"", 2))
    )
    assert sorted(list_rel_files(tmp_path, WalkState(), "rg")) == ["b.py", "src/a.py"]


# ── symlinked files ──────────────────────────────────────────────────────────


def _symlink(link: Path, target: Path | str, *, is_dir: bool = False) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(target, link, target_is_directory=is_dir)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create symlinks here: {exc}")


def _link_tree(root: Path) -> None:
    """Symlinks of every kind the walk and rg treat differently."""
    _parity_tree(root)
    _symlink(root / "CLAUDE.md", "README.md")              # the case that matters
    _symlink(root / "src" / "alias.py", root / "src" / "a.py")
    _symlink(root / "dangling.py", root / "missing.py")    # the walk lists it
    _symlink(root / "linked_dir", root / "docs", is_dir=True)  # never entered
    _symlink(root / "node_modules" / "pkg" / "l.js", root / "app.py")  # pruned
    _symlink(root / "untracked" / "deep" / "u.md", root / "README.md")
    _symlink(root / "generated" / "ignored.py", root / "app.py")  # gitignored dir


def _git(root: Path, *args: str) -> None:
    import subprocess

    subprocess.run(
        ["git", "-c", "init.defaultBranch=main", *args], cwd=root, check=True,
        capture_output=True,
    )


@needs_rg
@pytest.mark.parametrize("in_git", [False, True], ids=["plain-dir", "git-repo"])
@pytest.mark.parametrize("pattern", ["*", "*.md", "src/*.py", "**/*.py"])
def test_glob_engines_agree_on_symlinked_files(tmp_path, pattern, in_git) -> None:
    """rg --files lists no symlinks; the probe adds the ones the walk lists
    (any link not resolving to a directory) without entering linked dirs."""
    _link_tree(tmp_path)
    if in_git:
        if shutil.which("git") is None:
            pytest.skip("git not installed")
        shutil.rmtree(tmp_path / ".git")  # the parity tree's stand-in
        _git(tmp_path, "init", "-q")
        # Tracked: CLAUDE.md and src/alias.py. Left untracked: dangling.py,
        # the untracked/ tree and the gitignored generated/ tree.
        _git(tmp_path, "add", "CLAUDE.md", "src/alias.py", "src/a.py", "README.md")
    via_rg = glob_mod._glob(pattern, tmp_path, glob_mod.MAX_LIMIT, rg=RG).text
    via_walk = glob_mod._glob(pattern, tmp_path, glob_mod.MAX_LIMIT, rg=None).text
    assert via_rg == via_walk
    if pattern == "*":
        listed = via_rg.splitlines()[1:]
        assert {"CLAUDE.md", "src/alias.py", "dangling.py", "untracked/deep/u.md",
                "generated/ignored.py"} <= set(listed)
        assert not any(line.startswith(("linked_dir", "node_modules")) for line in listed)


# ── Grep ─────────────────────────────────────────────────────────────────────


def _body(text: str) -> tuple[list[str], list[str]]:
    """(sorted match lines, notes) from a Grep result, header dropped."""
    lines = text.splitlines()[1:]
    notes = [ln for ln in lines if ln.startswith("[")]
    return sorted(ln for ln in lines if not ln.startswith("[")), notes


async def _grep_both(root: Path, monkeypatch, **input) -> tuple[str, str]:
    monkeypatch.setattr(grep_mod.shutil, "which", lambda _name: RG)
    ctx = ToolCtx(cwd=str(root))
    via_rg = (await grep_mod.handler({"pattern": "needle", **input}, ctx)).text
    monkeypatch.setattr(grep_mod.shutil, "which", lambda _name: None)
    ctx = ToolCtx(cwd=str(root))
    via_py = (await grep_mod.handler({"pattern": "needle", **input}, ctx)).text
    assert via_rg.startswith(f"searched via rg under {root}")
    assert via_py.startswith(f"searched via python-fallback under {root}")
    return via_rg, via_py


@needs_rg
@pytest.mark.parametrize("glob", [None, "*.py", "src/**", "!{src/**,docs/**}", "*.{md,toml}"])
async def test_grep_engines_agree_under_no_ignore(tmp_path, monkeypatch, glob) -> None:
    """With no_ignore the Python fallback and rg search the same files, and
    print the same absolute ``path:line:content`` lines."""
    _parity_tree(tmp_path)
    extra = {"glob": glob} if glob else {}
    via_rg, via_py = await _grep_both(tmp_path, monkeypatch, no_ignore=True, **extra)
    assert via_rg.startswith(f"searched via rg under {tmp_path}")
    assert via_py.startswith(f"searched via python-fallback under {tmp_path}")
    assert _body(via_rg) == _body(via_py)
    for line in _body(via_rg)[0]:
        if line != "(no matches)":
            match = grep_mod._MATCH_LINE_RE.match(line)
            assert match is not None, line
            assert Path(match.group(1)).is_absolute(), line
            assert Path(match.group(1)).is_file(), line


@needs_rg
async def test_grep_withholds_credential_hits_in_both_engines(tmp_path, monkeypatch) -> None:
    _parity_tree(tmp_path)
    for text in await _grep_both(tmp_path, monkeypatch, no_ignore=True):
        assert "needle-secret" not in text and "needle-private-key" not in text
        assert "hits in credential-pattern files" in text
        assert f"{tmp_path}{os.sep}app.py:1:needle here" in text
    # Skipped for content reasons by both: binary, over 2MB, pruned dirs.
    for text in await _grep_both(tmp_path, monkeypatch, no_ignore=True):
        for absent in ("blob.bin", "huge.txt", "node_modules", f"build{os.sep}out.py"):
            assert absent not in text


@needs_rg
async def test_grep_engines_agree_on_a_single_file(tmp_path, monkeypatch) -> None:
    """``path`` naming one file prints ``path:line:content`` too, as described."""
    target = _write(tmp_path, "src/a.py", "x\nneedle: 1\n")
    for text in await _grep_each_engine(tmp_path, monkeypatch, path="src/a.py"):
        assert _body(text) == ([f"{target}:2:needle: 1"], [])


async def _grep_each_engine(cwd: Path, monkeypatch, **input) -> list[str]:
    texts = []
    for engine in ([RG] if RG else []) + [None]:
        monkeypatch.setattr(grep_mod.shutil, "which", lambda _name, e=engine: e)
        out = await grep_mod.handler({"pattern": "needle", **input}, ToolCtx(cwd=str(cwd)))
        assert not out.is_error, out.text
        texts.append(out.text)
    return texts


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")


async def test_grep_checks_hits_under_an_absolute_symlinked_root(tmp_path, monkeypatch) -> None:
    """#1778: an absolute root that is a symlink to ``~/.aws``. The hit prints
    as ``<link>/credentials``; its resolved path is ``.aws/credentials``."""
    _write(tmp_path, "home/.aws/credentials", "needle-aws-secret\n")
    _write(tmp_path, "home/.aws/notes.txt", "needle in notes\n")
    link = tmp_path / "aws-link"
    _symlink_or_skip(link, tmp_path / "home" / ".aws")
    for text in await _grep_each_engine(tmp_path, monkeypatch, path=str(link)):
        assert "needle-aws-secret" not in text, text
        assert "hits in credential-pattern files" in text, text
        assert f"{link}{os.sep}notes.txt:1:needle in notes" in text, text


async def test_grep_checks_symlinked_files_inside_the_tree(tmp_path, monkeypatch) -> None:
    """A file under the root that links to ``.env`` is withheld by its target."""
    _write(tmp_path, "secrets/.env", "API_TOKEN=needle-secret\n")
    _write(tmp_path, "proj/app.py", "needle here\n")
    _symlink_or_skip(tmp_path / "proj" / "notes.txt", tmp_path / "secrets" / ".env")
    for text in await _grep_each_engine(tmp_path, monkeypatch, path=str(tmp_path / "proj")):
        assert "needle-secret" not in text, text
        assert "app.py:1:needle here" in text, text


async def test_grep_withholds_a_credential_file_with_a_newline_in_its_name(
    tmp_path, monkeypatch
) -> None:
    """#1778: rg prints ``./.env.site\\nconfig\\0<line>``; splitting on the
    newline first saw only ``config`` and returned the secret."""
    try:
        _write(tmp_path, ".env.site\nconfig", "API_TOKEN=needle-secret\n")
    except OSError:
        pytest.skip("file names cannot hold a newline here")
    _write(tmp_path, "app.py", "needle here\n")
    for text in await _grep_each_engine(tmp_path, monkeypatch, no_ignore=True):
        assert "needle-secret" not in text, text
        assert "hits in credential-pattern files" in text, text
        assert f"{tmp_path}{os.sep}app.py:1:needle here" in text, text


@needs_rg
async def test_grep_rg_output_ignores_the_users_rg_config(tmp_path, monkeypatch) -> None:
    """A user config with ``--context=1`` makes rg print bare ``--`` separators
    and context lines with no NUL, which the path framing would read as the
    start of the next file name."""
    config = tmp_path / "rgrc"
    config.write_text("--context=1\n--column\n")
    monkeypatch.setenv("RIPGREP_CONFIG_PATH", str(config))
    root = tmp_path / "tree"
    _write(root, "a.py", "x\nneedle a\ny\n\n\n\nz\n")
    _write(root, "b.py", "x\nneedle b\ny\n")
    out = await grep_mod.handler({"pattern": "needle"}, ToolCtx(cwd=str(root)))
    lines, notes = _body(out.text)
    assert sorted(lines) == [
        f"{root}{os.sep}a.py:2:needle a", f"{root}{os.sep}b.py:2:needle b",
    ], out.text


@needs_rg
async def test_grep_rg_stops_at_the_cap(tmp_path, monkeypatch) -> None:
    for i in range(60):
        _write(tmp_path, f"f{i:02}.txt", "needle\n" * 20)
    kills: list[object] = []
    real_kill = grep_mod._kill

    def spy(proc) -> None:
        kills.append(proc)
        real_kill(proc)

    monkeypatch.setattr(grep_mod, "_kill", spy)
    out = await grep_mod.handler({"pattern": "needle", "limit": 7}, ToolCtx(cwd=str(tmp_path)))
    assert not out.is_error
    lines, notes = _body(out.text)
    assert len(lines) == 7
    assert notes == [
        "[search truncated: match cap 7 reached — pass a higher limit or narrow the pattern]"
    ]
    assert kills, "rg should have been stopped once the cap was exceeded"


async def test_grep_rg_reassembles_lines_split_across_reads(tmp_path, monkeypatch) -> None:
    """A long match line spans many 64KB reads and has no trailing newline."""
    monkeypatch.setattr(grep_mod.shutil, "which", lambda _name: "/usr/bin/rg")
    long_line = "./min.js\x001:" + "needle," * 30_000

    async def fake_exec(*args, **kwargs):
        return FakeRgProc(stdout=f"./a.py\x002:needle\n{long_line}".encode())

    monkeypatch.setattr(grep_mod.asyncio, "create_subprocess_exec", fake_exec)
    out = await grep_mod.handler({"pattern": "needle"}, ToolCtx(cwd=str(tmp_path)))
    assert f"{tmp_path}{os.sep}a.py:2:needle" in out.text
    assert "min.js:1:needle,needle" in out.text
    # The output bound still applies: the giant line is cut on its own.
    assert out.text.endswith("… [line truncated]")
    assert len(out.text) < 3 * grep_mod.MAX_LINE_CHARS

"""The "# Workspace facts" bootstrap card (round-9 audit, item 2).

Twelve-plus sessions each re-discovered the same environment facts by probing:
node_modules missing in a fresh worktree, which interpreter has pytest, that
the agent browser lives on another host, that the app's own UI rejects
proxied requests, that vite.config.ts does not exist. The card states the ones
that are TRUE for this worker, once per session, and never varies per turn.
"""
from __future__ import annotations

import os
import sys

import pytest

from app.core import environment as env


@pytest.fixture(autouse=True)
def _fresh_pytest_probe(monkeypatch):
    """Each test pins the interpreter answer explicitly; never probe PATH."""
    monkeypatch.setattr(env, "_PYTEST_PROBE", {})
    monkeypatch.setattr(env, "_interpreter_has_pytest", lambda exe: False)
    import shutil
    original = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "pytest" else original(name))


def _shuffle_checkout(tmp_path, *, node_modules=False, vite_ts=False):
    root = tmp_path / "ai-shuffle"
    (root / "app").mkdir(parents=True)
    (root / "app" / "preview.py").write_text("# preview")
    (root / "fluid").mkdir()
    (root / "tests").mkdir()
    (root / "tests" / "pg_shim.py").write_text("# shim")
    (root / "frontend").mkdir()
    (root / "frontend" / "package.json").write_text("{}")
    (root / "frontend" / "package-lock.json").write_text("{}")
    (root / "frontend" / "vite.config.js").write_text("export default {}")
    if vite_ts:
        (root / "frontend" / "vite.config.ts").write_text("export default {}")
    if node_modules:
        (root / "frontend" / "node_modules" / ".bin").mkdir(parents=True)
    return root


def test_a_sveltekit_3_tree_linked_from_another_checkout_is_not_reported_installed(tmp_path):
    """A worktree linked before SvelteKit 3: its sync would overwrite the other checkout's types."""
    other = tmp_path / "parent" / "frontend" / "node_modules"
    (other / ".bin").mkdir(parents=True)
    (other / "@sveltejs" / "kit").mkdir(parents=True)
    kit = other / "@sveltejs" / "kit" / "package.json"
    root = _shuffle_checkout(tmp_path)
    os.symlink(other, root / "frontend" / "node_modules", target_is_directory=True)

    kit.write_text('{"version": "3.2.0"}')
    facts = "\n".join(env._node_dependency_facts(root))
    assert "node_modules in frontend is linked from another checkout" in facts
    assert "Delete the link itself" in facts and "installed in frontend" not in facts

    # SvelteKit 2 generates into the package's own .svelte-kit: sharing is fine.
    kit.write_text('{"version": "2.70.4"}')
    facts = "\n".join(env._node_dependency_facts(root))
    assert "installed in frontend" in facts and "linked from another checkout" not in facts


def test_card_is_byte_stable_and_bounded(tmp_path, monkeypatch):
    """It lives in the cached prompt prefix: two renders in one session must
    be identical, and it must stay under the ~600-token ceiling."""
    monkeypatch.setattr(env, "_PYTEST_PROBE", {"value": sys.executable})
    root = _shuffle_checkout(tmp_path)
    kwargs = dict(browser_host="10.0.0.30", app_port=8000,
                  preview_url="http://10.0.0.30:8002/api/v1/auth/preview-access?token=t&next=/")
    first = env.workspace_facts_card(str(root), **kwargs)
    second = env.workspace_facts_card(str(root), **kwargs)
    assert first == second
    assert len(first) <= env.WORKSPACE_FACTS_MAX_CHARS


class _ConsoleScript:
    """A fake ``pytest`` console script on disk whose spawns are counted."""

    def __init__(self, tmp_path, monkeypatch, returncode=0):
        import shutil
        import subprocess

        self.path = tmp_path / "tools" / "pytest"
        self.path.parent.mkdir()
        self.path.write_text("#!/bin/sh\n")
        self.returncode = returncode
        self.spawns: list = []
        monkeypatch.setattr(env, "_PYTEST_PROBE", {"value": None})
        monkeypatch.setattr(shutil, "which", lambda name: str(self.path) if name == "pytest" else None)

        def run(cmd, **kwargs):
            self.spawns.append(list(cmd))
            return subprocess.CompletedProcess(cmd, self.returncode)

        monkeypatch.setattr(subprocess, "run", run)

    def card(self, tmp_path):
        return env.workspace_facts_card(str(tmp_path / "ai-shuffle"), app_port=8000)

    def works_in(self, card):
        return f"`{self.path}` works" in card


def _console_script(tmp_path, monkeypatch, returncode=0):
    _shuffle_checkout(tmp_path)
    return _ConsoleScript(tmp_path, monkeypatch, returncode)


def test_console_pytest_probe_spawns_once_per_process(tmp_path, monkeypatch):
    """Every new chat's first connect builds the card; ``pytest --version`` cost
    300-400 ms each time on a worker whose own interpreter lacks pytest.
    Ratchet: one spawn per process for a working console script."""
    monkeypatch.delenv(env.PYTEST_PROBE_ONCE_ENV, raising=False)
    script = _console_script(tmp_path, monkeypatch)
    cards = [script.card(tmp_path) for _ in range(3)]
    assert len(script.spawns) == 1
    assert cards[0] == cards[1] == cards[2]
    assert script.works_in(cards[0])


def test_a_failed_console_probe_is_not_remembered(tmp_path, monkeypatch):
    """A ``pytest --version`` that times out under load must not tell every
    later chat to install pytest: the next card probes again and recovers."""
    monkeypatch.delenv(env.PYTEST_PROBE_ONCE_ENV, raising=False)
    script = _console_script(tmp_path, monkeypatch, returncode=1)
    assert not script.works_in(script.card(tmp_path))
    assert not script.works_in(script.card(tmp_path))
    assert len(script.spawns) == 2  # one per card while it fails, as before
    script.returncode = 0
    assert script.works_in(script.card(tmp_path))
    assert script.works_in(script.card(tmp_path))
    assert len(script.spawns) == 3  # then remembered


def test_a_replaced_console_script_is_probed_again(tmp_path, monkeypatch):
    """Same path, new file (an upgrade, or a broken reinstall): its identity
    changed, so the remembered success no longer answers for it."""
    import os

    monkeypatch.delenv(env.PYTEST_PROBE_ONCE_ENV, raising=False)
    script = _console_script(tmp_path, monkeypatch)
    assert script.works_in(script.card(tmp_path))
    script.path.write_text("#!/bin/sh\nexit 1\n")
    st = script.path.stat()
    os.utime(script.path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    script.returncode = 1
    assert not script.works_in(script.card(tmp_path))
    assert len(script.spawns) == 2


def test_an_atomic_replacement_keeping_size_and_mtime_is_probed_again(tmp_path, monkeypatch):
    """A venv restored from a backup, or an atomic replace that preserves
    times: same path, size and mtime, but a different file."""
    import os

    monkeypatch.delenv(env.PYTEST_PROBE_ONCE_ENV, raising=False)
    script = _console_script(tmp_path, monkeypatch)
    assert script.works_in(script.card(tmp_path))
    old = script.path.stat()
    staged = script.path.with_name("pytest.new")
    staged.write_text(script.path.read_text())
    os.utime(staged, ns=(old.st_atime_ns, old.st_mtime_ns))
    os.replace(staged, script.path)
    new = script.path.stat()
    assert (new.st_size, new.st_mtime_ns) == (old.st_size, old.st_mtime_ns)
    script.returncode = 1
    assert not script.works_in(script.card(tmp_path))
    assert len(script.spawns) == 2


def test_prewarm_runs_the_probe_off_the_card_path(tmp_path, monkeypatch):
    """The first turn after a restart starts the probe early; the card it
    builds later then spawns nothing, and a warm process skips the prewarm."""
    monkeypatch.delenv(env.PYTEST_PROBE_ONCE_ENV, raising=False)
    import importlib.util

    script = _console_script(tmp_path, monkeypatch)
    monkeypatch.setattr(env, "_PYTEST_PROBE", {})
    find_spec = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None if name == "pytest" else find_spec(name, *a))
    assert env.pytest_probe_pending() is True
    env.prewarm_pytest_probe()
    assert script.spawns == [[str(script.path), "--version"]]
    assert env.pytest_probe_pending() is False
    script.card(tmp_path)
    assert len(script.spawns) == 1

    monkeypatch.setenv(env.PYTEST_PROBE_ONCE_ENV, "0")
    assert env.pytest_probe_pending() is False  # nothing to warm without the cache


def test_console_pytest_probe_kill_switch_probes_every_card(tmp_path, monkeypatch):
    monkeypatch.setenv(env.PYTEST_PROBE_ONCE_ENV, "0")
    script = _console_script(tmp_path, monkeypatch)
    spawns = script.spawns
    root = tmp_path / "ai-shuffle"
    for _ in range(3):
        env.workspace_facts_card(str(root), app_port=8000)
    assert len(spawns) == 3


def test_card_never_raises(monkeypatch):
    monkeypatch.setattr(env, "_node_dependency_facts", lambda cwd: (_ for _ in ()).throw(OSError("boom")))
    card = env.workspace_facts_card("/nowhere", browser_host="10.0.0.1", app_port=8000)
    assert card.startswith(env.WORKSPACE_FACTS_HEADER)


# ─── Fitting the ceiling: whole facts only ───────────────────────────────────
#
# A real session on a container worker got a card cut mid-sentence at
# "- Frontend: the Vite config is `…": the old code sliced the text at the
# ceiling. These pin the realistic worst case (AI Shuffle checkout, node
# dependencies missing in some packages, a long interpreter path, a remote
# browser host and a preview link with a ~150-character token) and the
# whole-line rule for any ceiling.

_SAMPLE_TOKEN = "v1." + "Q" * 48 + ".1700000000." + "0" * 64
_SAMPLE_TOKEN += "z" * (150 - len(_SAMPLE_TOKEN))
_WORST_URL = f"http://10.0.0.30:8002/api/v1/auth/preview-access?token={_SAMPLE_TOKEN}&next=/"
_LONG_PYTHON = "/opt/app-updates/versions/" + "0" * 40 + "/venv/bin/python"


def _worst_case_checkout(tmp_path):
    root = _shuffle_checkout(tmp_path)
    for pkg in ("browser-mcp", "tools", "desktop"):
        (root / pkg).mkdir()
        (root / pkg / "package.json").write_text("{}")
        (root / pkg / "package-lock.json").write_text("{}")
    (root / "tools" / "node_modules" / ".bin").mkdir(parents=True)
    (root / "mobile").mkdir()
    (root / "mobile" / "package.json").write_text("{}")
    return root


def _render_worst(root, monkeypatch, ceiling=None):
    monkeypatch.setattr(env, "_PYTEST_PROBE", {"value": _LONG_PYTHON})
    if ceiling is not None:
        monkeypatch.setattr(env, "WORKSPACE_FACTS_MAX_CHARS", ceiling)
    return env.workspace_facts_card(
        str(root), browser_host="10.0.0.30", app_port=8000, preview_url=_WORST_URL,
    )


def _fact_lines(card):
    """The card's lines after the header and the baseline sentence."""
    return card.split("\n")[2:]


@pytest.mark.parametrize("ceiling", range(250, 2500, 41))
def test_over_ceiling_card_drops_whole_facts_never_part_of_one(tmp_path, monkeypatch, ceiling):
    root = _worst_case_checkout(tmp_path)
    full = _fact_lines(_render_worst(root, monkeypatch, ceiling=10**6))
    card = _render_worst(root, monkeypatch, ceiling=ceiling)
    assert len(card) <= ceiling
    assert card.startswith(env.WORKSPACE_FACTS_HEADER + "\n")
    lines = _fact_lines(card)
    kept = [line for line in lines if line.startswith("- ")]
    # Every kept line is one of the produced facts, whole, in the same order.
    assert kept == [line for line in full if line in kept]
    assert set(kept) <= set(full)
    rest = lines[len(kept):]
    if len(kept) < len(full):
        assert len(rest) == 1 and rest[0].startswith("Left out to fit the size limit")
        assert lines[-1] == rest[0]
    else:
        assert rest == []
    # The link is whole or absent: never a cut token.
    if _SAMPLE_TOKEN[:20] in card:
        assert _WORST_URL in card


def test_over_ceiling_card_leaves_out_lowest_ranked_facts_first(tmp_path, monkeypatch):
    root = _worst_case_checkout(tmp_path)
    full = _render_worst(root, monkeypatch, ceiling=10**6)
    branch = next(line for line in _fact_lines(full) if line.startswith("- Branch UI preview:"))
    # Room for everything but the branch-preview recipe: the lower-ranked
    # facts go first, and the link, node, browser and Python facts stay.
    card = _render_worst(root, monkeypatch, ceiling=len(full) - len(branch) + 40)
    assert _WORST_URL in card
    for kept in ("- Node: node_modules MISSING", "- Mobile:", "- Agent browser:", "- Python:"):
        assert kept in card
    assert "- Branch UI preview:" not in card
    note = card.split("\n")[-1]
    assert note.startswith("Left out to fit the size limit")
    assert "Branch UI preview" in note

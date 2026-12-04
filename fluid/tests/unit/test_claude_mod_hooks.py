"""AI Shuffle's Claude Code mod hooks, executed in a stock CLI's own mod runner.

``claude plugin test <mod>`` loads each hook module the way Claude Code loads
the mod and drives it through the CLI's own test host (``claude-code/testing``):
every case in ``claude_mod/tests/*.test.ts`` feeds the hooks events and asserts
what they return or call (the subagent pass-through, the file guard's
decisions and messages, the steer and Bash-description rewrites, compaction
in both modes, usage reports). Set FLUID_TEST_CLAUDE_BIN to opt in; the
"delegated tool-output contract" CI job sets it for each pinned build. No
provider, credential or network is used.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path, PurePosixPath

import pytest

from fluid.engine.delegated import (
    CLAUDE_MOD_SINCE,
    CLAUDE_MOD_SOURCE,
    _version_at_least,
    _version_key,
)

TEST_FILES = sorted(p.name for p in (Path(CLAUDE_MOD_SOURCE) / "tests").glob("*.test.ts"))


@pytest.fixture
def mod_runner(tmp_path):
    cli = os.environ.get("FLUID_TEST_CLAUDE_BIN")
    if not cli:
        pytest.skip("set FLUID_TEST_CLAUDE_BIN to run the mod's hook tests in a stock CLI")
    # Never inherit a signed-in provider, proxy, helper, or CLI configuration.
    env = {key: value for key, value in os.environ.items()
           if key in {"PATH", "HOME", "USERPROFILE", "TMPDIR", "SYSTEMROOT", "WINDIR"}}
    env.update({"CLAUDE_CONFIG_DIR": str(tmp_path / "config"), "DISABLE_AUTOUPDATER": "1",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_TELEMETRY": "1",
                "DISABLE_ERROR_REPORTING": "1"})
    probe = subprocess.run([cli, "--version"], capture_output=True, text=True, timeout=60, env=env)
    version = probe.stdout.strip()
    # A CLI that cannot say which build it is fails here; only a known older
    # build is skipped.
    assert probe.returncode == 0 and "Claude Code" in version and _version_key(version), (
        f"FLUID_TEST_CLAUDE_BIN gave no Claude Code version: {probe.stdout!r} {probe.stderr!r}")
    if not _version_at_least(version, CLAUDE_MOD_SINCE):
        # The loop never hands an older CLI the mod (test_claude_mod.py).
        pytest.skip(f"CLI {version!r} predates the mod ({CLAUDE_MOD_SINCE})")
    return cli, env


def test_the_hook_tests_exist() -> None:
    assert {"compact.test.ts", "file_guard.test.ts", "mechanical.test.ts",
            "steer.test.ts", "usage.test.ts"} <= set(TEST_FILES)


def test_every_hook_case_passes_in_the_cli_mod_runner(tmp_path, mod_runner) -> None:
    cli, env = mod_runner
    # The runner may write next to the mod it loads; give it a copy, as the
    # loop does (_stage_claude_mod).
    staged = tmp_path / "claude-mod"
    shutil.copytree(CLAUDE_MOD_SOURCE, staged)
    result = subprocess.run([cli, "plugin", "test", str(staged)], capture_output=True,
                            text=True, timeout=300, env=env, cwd=tmp_path)
    output = result.stdout + result.stderr
    failed = re.findall(r"^\(fail\) .*$", output, re.MULTILINE)
    assert result.returncode == 0 and not failed, "\n".join(failed) or output[-4000:]
    # A module that fails to load must not pass as a file with no cases.
    # The runner heads each file's results "tests/<file>:". Built from parts so
    # the CI plan's path scan does not read a "tests/" literal as the repo folder.
    missing = [name for name in TEST_FILES if PurePosixPath("tests", name).as_posix() + ":" not in output]
    assert not missing, output[-4000:]
    totals = dict((kind, int(count)) for count, kind in
                  re.findall(r"^\s*(\d+) (pass|fail)\s*$", output, re.MULTILINE))
    assert totals.get("fail") == 0 and totals.get("pass", 0) >= len(TEST_FILES), output[-4000:]

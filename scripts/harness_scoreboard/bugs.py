"""Turn bugs we really fixed into Harbor tasks.

A task is the repository one commit before the fix, a description of the
symptom, and the tests that shipped with the fix. The agent never sees those
tests: Harbor uploads them after it stops. ``bugs.toml`` lists the bugs.

Only bugs outside ``fluid/`` qualify. The Fluid arms install a current Fluid
wheel in the task container, so a bug fixed inside ``fluid/`` would have its
answer on disk for those arms and no other.
"""
from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BUGS = Path(__file__).with_name("bugs.toml")
# What the agent works on. Web assets and docs are left out: no bug needs them.
SOURCE_PATHS = ("app", "fluid", "scripts", "migrations", "conftest.py", "pytest.ini", "requirements.txt")

# The repository is put on the image's own Python path with a .pth file, never
# with PYTHONPATH: that would reach the Fluid arms' separate Python too, and
# they would run the task's old fluid/ instead of the wheel under test.
DOCKERFILE = """\
FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt pytest pytest-asyncio pytest-mock pytest-timeout pytest-socket freezegun PyYAML distlib
WORKDIR /app
ADD repo.tar /app
RUN git init -q && git add -A && git -c user.name=task -c user.email=task@example.com commit -qm "Initial commit"
RUN printf '/app\\n/app/fluid\\n' > "$(python -c 'import site; print(site.getsitepackages()[0])')/repo.pth"
"""

# The setup phase is public so the harness can be installed. The agent phase
# reaches only the model (Harbor adds that host), so nobody can download the
# fix from the public repository.
TASK_TOML = """\
schema_version = "1.4"

[metadata]
category = "ai-shuffle-bug"

[agent]
timeout_sec = 1200.0
network_mode = "allowlist"

[verifier]
timeout_sec = 600.0

[environment]
build_timeout_sec = 1800.0
memory_mb = 4096
"""

TEST_SH = """\
#!/bin/bash
# No reward is written until the hidden tests ran to an end: Harbor then sees a
# broken verifier, not a wrong answer. The whole tests/ tree is replaced, so an
# edited test or conftest cannot pass.
mkdir -p /logs/verifier
rm -rf /app/tests && tar -xf /tests/tests.tar -C /app || exit 1
cd /app || exit 1
unset PYTEST_ADDOPTS
{command}
status=$?
[ "$status" -lt 128 ] || exit 1  # killed, for example out of memory
if [ "$status" = 0 ]; then echo 1; else echo 0; fi > /logs/verifier/reward.txt
"""

INSTRUCTION = """\
You are working in the repository at /app, a Python web application (`app/`) \
with its agent engine (`fluid/`).

{report}

Fix the bug in the source code. Hidden tests check the behaviour described \
above, and the existing tests of the code you change must keep passing. The one \
exception is an existing test that expects the behaviour reported as wrong: \
that test is out of date. Run \
tests with `python -m pytest <file>`. There is no internet access.
"""


def load(path: Path = BUGS) -> list[dict]:
    bugs = tomllib.loads(path.read_text(encoding="utf-8"))["bug"]
    ids = [b["id"] for b in bugs]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate bug id")
    for bug in bugs:
        if not re.fullmatch(r"[a-z0-9-]+", bug["id"]) or not re.fullmatch(r"[0-9a-f]{40}", bug["fix"]):
            raise ValueError(f"{bug['id']}: needs a lower-case id and a full commit SHA")
    return bugs


def _git(*args: str) -> bytes:
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True).stdout


def source_files(bug: dict) -> list[str]:
    """Files the fix changed that belong in the solution: no tests, no docs."""
    changed = _git("show", "--name-only", "--format=", bug["fix"]).decode().split("\n")
    files = [f for f in changed if f.startswith(("app/", "fluid/", "scripts/"))]
    if any(f.startswith("fluid/fluid/") for f in files):
        raise ValueError(f"{bug['id']}: the fix touches fluid/fluid, which the Fluid arms install")
    return [f for f in files if not f.startswith("fluid/")]


def archive(rev: str, paths: tuple[str, ...]) -> bytes:
    present = {p for p in paths if _git("ls-tree", "--name-only", rev, "--", p).strip()}
    return _git("archive", rev, *[p for p in paths if p in present])


def test_command(bug: dict, python: str = "python") -> list[str]:
    skip = [f"--deselect={name}" for name in bug.get("skip", [])]
    return [python, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--timeout=120", *skip, *bug["tests"]]


def build(out: Path) -> list[Path]:
    """Write one Harbor task folder per bug; an existing folder is replaced."""
    made = []
    for bug in load():
        task = out / bug["id"]
        shutil.rmtree(task, ignore_errors=True)
        base = bug["fix"] + "^"
        for sub in ("environment", "tests", "solution"):
            (task / sub).mkdir(parents=True)
        (task / "task.toml").write_text(TASK_TOML, encoding="utf-8")
        (task / "instruction.md").write_text(
            INSTRUCTION.format(report=bug["report"].strip()), encoding="utf-8")
        (task / "environment/Dockerfile").write_text(DOCKERFILE, encoding="utf-8")
        (task / "environment/requirements.txt").write_bytes(_git("show", f"{base}:requirements.txt"))
        (task / "environment/repo.tar").write_bytes(archive(base, (*SOURCE_PATHS, "tests")))
        (task / "tests/tests.tar").write_bytes(archive(bug["fix"], ("tests",)))
        (task / "tests/test.sh").write_text(
            TEST_SH.format(command=" ".join(test_command(bug))), encoding="utf-8")
        (task / "solution/fix.patch").write_bytes(
            _git("diff", "--binary", base, bug["fix"], "--", *source_files(bug)))
        (task / "solution/solve.sh").write_text(
            "#!/bin/bash\ncd /app && git apply /solution/fix.patch\n", encoding="utf-8")
        made.append(task)
    return made


def check(bug: dict, python: str = sys.executable) -> dict[str, bool]:
    """Run the hidden tests on the old and the fixed code, without Docker.

    A usable bug fails before the fix and passes after it."""
    result = {}
    with tempfile.TemporaryDirectory(prefix="scoreboard-bug-") as tmp:
        for name, rev in (("before", bug["fix"] + "^"), ("after", bug["fix"])):
            tree, data = Path(tmp, name), Path(tmp, f"{name}-data")
            data.mkdir()
            for blob in (archive(rev, SOURCE_PATHS), archive(bug["fix"], ("tests",))):
                with tarfile.open(fileobj=io.BytesIO(blob)) as tar:
                    tar.extractall(tree, filter="data")
            # A clean environment: a worker's shell names its live database.
            env = {"PATH": os.environ.get("PATH", ""), "HOME": str(data), "DATA_DIR": str(data),
                   "LANG": "C.UTF-8", "PYTHONPATH": os.pathsep.join([str(tree), str(tree / "fluid")])}
            run = subprocess.run(test_command(bug, python), check=False, cwd=tree, env=env, capture_output=True,
                                 text=True, timeout=900)
            result[name] = run.returncode == 0
            if name == "after" and run.returncode:
                print(run.stdout[-3000:], file=sys.stderr)
    return result

"""Exercise the real audit subprocess boundary without contacting PyPI."""
import json
from pathlib import Path
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import dependency_audit
import pip_audit_retry as audit

READ_TIMEOUT = (
    "requests.exceptions.ReadTimeout: HTTPSConnectionPool(host='pypi.org', port=443): "
    "Read timed out. (read timeout=15)\n"
)
CLEAN = '{"dependencies": [{"name": "example", "vulns": []}]}'
FINDINGS = '{"dependencies": [{"name": "example", "vulns": [{"id": "TEST-1"}]}]}'
PRODUCER = """import json
import os
import sys
import time
from pathlib import Path

state = Path(os.environ["AUDIT_SCENARIO"])
data = json.loads(state.read_text())
index = data["attempts"]
data["attempts"] += 1
data.setdefault("starts", []).append(time.monotonic())
data.setdefault("argv", []).append(sys.argv[1:])
state.write_text(json.dumps(data))
step = data["steps"][min(index, len(data["steps"]) - 1)]
print(step.get("stdout", ""), end="", flush=True)
print(step.get("stderr", ""), end="", file=sys.stderr, flush=True)
if step.get("child_sleep"):
    import subprocess
    child = subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({step['child_sleep']})"])
    data["child_pid"] = child.pid
    state.write_text(json.dumps(data))
time.sleep(step.get("sleep", 0))
sys.exit(step.get("code", 0))
"""


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    # The child resolves -m pip_audit to this isolated scripted transport.
    # subprocess creation, exit codes, capture, deadlines and sleeps stay real.
    (tmp_path / "pip_audit.py").write_text(PRODUCER, encoding="utf-8")
    state = tmp_path / "scenario.json"
    monkeypatch.setenv("AUDIT_SCENARIO", str(state))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))

    def prepare(steps):
        state.write_text(json.dumps({"attempts": 0, "steps": steps}), encoding="utf-8")
        return state

    return prepare


def invoke(scenario, steps, arguments=("--skip-editable",)):
    state = scenario(steps)
    started = time.monotonic()
    result = audit.run_audit(arguments, python=sys.executable, cwd=state.parent)
    return result, json.loads(state.read_text()), time.monotonic() - started


@pytest.mark.parametrize("stdout", [FINDINGS, "example 1.0 TEST-1 2.0\n"])
def test_findings_fail_without_retry(scenario, stdout):
    result, data, _ = invoke(scenario, [
        {"stdout": stdout, "stderr": "Found 1 known vulnerability in 1 package\n", "code": 1},
        {"stdout": CLEAN},
    ])
    assert result.returncode == 1 and result.stdout == stdout
    assert "Found 1" in result.stderr and data["attempts"] == 1


def test_findings_after_transport_failure_still_fail(scenario, monkeypatch):
    monkeypatch.setattr(audit, "BACKOFF", (0.01, 0.02))
    result, data, _ = invoke(scenario, [
        {"stderr": READ_TIMEOUT, "code": 1}, {"stdout": FINDINGS, "code": 1}, {"stdout": CLEAN},
    ])
    assert result.returncode == 1 and result.stdout == FINDINGS
    assert data["attempts"] == 2 and READ_TIMEOUT in result.stderr


def assert_resolver_descendant_stopped(status):
    # A killed grandchild can briefly remain a zombie until init reaps it.
    for _ in range(50):
        try:
            if status.read_text().rsplit(")", 1)[1].split()[0] == "Z":
                break
        except (FileNotFoundError, ProcessLookupError):
            break
        time.sleep(0.01)
    else:
        pytest.fail("resolver descendant survived the audit deadline")


def test_expired_budget_does_not_launch_a_subprocess(scenario, monkeypatch):
    monkeypatch.setattr(audit, "TOTAL_TIMEOUT", 0)
    result, data, _ = invoke(scenario, [{"stdout": CLEAN}])
    assert result.returncode == 124 and data["attempts"] == 0


@pytest.mark.parametrize("steps,expected,summary,attempts", [
    ([{"stderr": READ_TIMEOUT, "code": 1}, {"stdout": CLEAN}], 0, "0 advisories", 2),
    ([{"stderr": READ_TIMEOUT, "code": 1}], 1, "UNAVAILABLE", 3),
    ([{"stdout": FINDINGS, "code": 1}], 1, "1 advisories", 1),
    ([{"code": 2, "stderr": "resolver failed\n"}], 1, "UNAVAILABLE", 1),
    ([{"stdout": CLEAN, "stderr": READ_TIMEOUT, "code": 1}], 1, "UNAVAILABLE", 1),
])
def test_strict_local_audit_uses_real_retrying_subprocess(scenario, monkeypatch, capsys,
                                                         steps, expected, summary, attempts):
    state = scenario(steps)
    monkeypatch.setattr(audit, "BACKOFF", (0.01, 0.02))
    monkeypatch.setattr(dependency_audit, "ROOT", state.parent)
    monkeypatch.setattr(dependency_audit, "audit_python", lambda: Path(sys.executable))
    (state.parent / "requirements.txt").write_text("example==1\n")
    assert dependency_audit.audit(strict=True) == expected
    output = capsys.readouterr().out
    assert summary in output
    # Existing local reports intentionally redact raw registry diagnostics.
    assert READ_TIMEOUT not in output
    assert json.loads(state.read_text())["attempts"] == attempts

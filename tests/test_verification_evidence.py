"""Local evidence consistency checks; no PR body or recorded command execution."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest


spec = importlib.util.spec_from_file_location('verification_evidence', Path(__file__).parents[1] / 'scripts' / 'verification_evidence.py')
evidence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evidence)


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / 'repo'
    path.mkdir()
    def git(*args):
        subprocess.run(['git', '-C', str(path), *args], check=True, capture_output=True)
    git('init')
    (path / 'source.txt').write_text('original')
    git('add', '.')
    git('-c', 'user.name=Evidence test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'fixture')
    return path


def command(xml=None, exit_code=0, extra=''):
    xml = xml or '<testsuite tests="2" failures="0" errors="0" skipped="1"><testcase name="pass"/><testcase name="skip"><skipped/></testcase></testsuite>'
    code = ("from pathlib import Path; import sys; "
            f"Path(sys.argv[1]).write_text({xml!r}); "
            "print('WARNING: retained output'); " + extra + f"sys.exit({exit_code})")
    return [sys.executable, '-c', code, '{junit}']


def test_checker_never_executes_command_from_manifest(repo, tmp_path):
    output = tmp_path / 'evidence'
    evidence.record(repo, output, command())
    manifest = output / 'evidence.json'
    result = json.loads(manifest.read_text())
    marker = tmp_path / 'must-not-exist'
    result['command'] = [sys.executable, '-c', f"open({str(marker)!r}, 'w').close()"]
    manifest.write_text(json.dumps(result))
    # The local manifest is unsigned. Checking does not grant its command authority.
    evidence.check(repo, output)
    assert not marker.exists()

"""Ratchet: how much code ``import app.main`` loads before the app can start.

Importing ``app.main`` is the largest part of a cold start (about 2 s of the
time to health-ready; docs/internal/perf.md, "Startup and imports"). The count
of first-party modules it loads is deterministic, unlike its wall-clock time,
and tracks it. Moving an import off the startup path lowers the count; lower
the budget with it. Raising it needs a reason: the module must be needed
before the first request, not on first use.
"""
import json
import subprocess
import sys
from pathlib import Path

from app.preview_run import free_port, preview_environment

ROOT = Path(__file__).resolve().parents[2]

# Counted on 2026-12-19 (main at c9f188188): 431 app.* and 161 fluid.* modules,
# plus app.static_assets, which serves the UI's hashed assets.
FIRST_PARTY_BUDGET = {"app": 432, "fluid": 161}

_PROBE = """import json, sys
import app.main
print('@COUNT@' + json.dumps(sorted(sys.modules)))
"""


def test_app_main_import_stays_within_its_module_budget(tmp_path):
    port = free_port()
    env = preview_environment(str(tmp_path), port, free_port(exclude=(port,)))
    process = subprocess.run([sys.executable, "-c", _PROBE], cwd=ROOT, env=env,
                             capture_output=True, text=True, timeout=180, check=False)
    assert process.returncode == 0, process.stderr[-3000:]
    line = next(line for line in process.stdout.splitlines() if line.startswith("@COUNT@"))
    modules = json.loads(line.removeprefix("@COUNT@"))
    for package, budget in FIRST_PARTY_BUDGET.items():
        loaded = [name for name in modules if name == package or name.startswith(package + ".")]
        assert len(loaded) <= budget, (
            f"import app.main now loads {len(loaded)} {package} modules (budget {budget}). "
            "Import new modules where they are first used, not at startup."
        )

"""One kernel process runs per agent, so what it imports is paid for by every agent."""
import subprocess
import sys
from pathlib import Path

import fluid.codemode

# Together 5 of the 18 MB a kernel used to take (measured after its first cell).
HEAVY = ("typing", "importlib.abc", "importlib.resources", "zipfile", "tempfile", "inspect", "asyncio", "subprocess")

PROBE = """
import sys
sys.path.insert(0, sys.argv[1])
import _runner, vfs
_runner._set_vfs({"Glob": "def Glob():\\n    return 'old'\\n"}, {})
vfs.install_finder(_runner._SOURCES, None, skills=_runner._SKILLS)
from tools import Glob
assert Glob() == "old"
_runner._set_vfs({"Glob": "def Glob():\\n    return 'new'\\n"}, {"mine": "X = 1\\n"})
vfs.make_namespace(allowlist=set(vfs.DEFAULT_ALLOWLIST), host_call=None)
from tools import Glob
import skills.mine
assert Glob() == "new" and skills.mine.X == 1
print(*[name for name in sys.argv[2:] if name in sys.modules])
"""


def test_a_kernel_starts_without_the_heavy_modules():
    # -S keeps site-packages' own start-up imports out of the answer.
    done = subprocess.run([sys.executable, "-I", "-S", "-c", PROBE, str(Path(fluid.codemode.__file__).parent), *HEAVY],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == []

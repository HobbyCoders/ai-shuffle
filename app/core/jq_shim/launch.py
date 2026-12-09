"""Entry point of bin/jq and bin/jq.bat, which execute this file by path.

Hooks may run the shim with any Python 3 that has only its standard library (a
project venv's python3, or a JQ_SHIM_PYTHON without fluid installed), and that
interpreter may already have imported unrelated ``app`` or ``fluid`` packages
at startup (sitecustomize, .pth files). So nothing here is imported through
those names: the engine files are loaded by path under a private package name,
and its one fluid dependency, fluid/tools/child_env.py (standard library
only), is loaded from the file this install ships. Those files are compiled
from source on every run, as the embedded copy was: no bytecode cache is read
(a stale one would run code other than the file on disk) or written into the
install tree. The standard library caches as for any script.
"""

from __future__ import annotations

import os
import sys
import types

_PACKAGE = "_ai_shuffle_jq_shim"
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))  # jq_shim, core, app

# Where each layout ships child_env.py, relative to the install root: a source
# checkout or update tree; the desktop bundle, whose fluid/ is the package
# itself; the Docker image, with app/ in /app and fluid/ copied to /opt/fluid.
CHILD_ENV_PATHS = (
    ("fluid", "fluid", "tools", "child_env.py"),
    ("fluid", "tools", "child_env.py"),
    ("..", "opt", "fluid", "fluid", "tools", "child_env.py"),
)
_CHILD_ENV = "fluid.tools.child_env"
_MISSING = object()


def _load(name: str, path: str) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__file__ = path
    module.__package__ = _PACKAGE  # resolves the engine's relative imports
    sys.modules[name] = module  # before executing it, as an import would
    with open(path, "rb") as f:
        code = compile(f.read(), path, "exec")
    exec(code, module.__dict__)  # noqa: S102 -- runs the shim's own shipped source
    return module


def _shipped_child_env() -> str | None:
    for parts in CHILD_ENV_PATHS:
        path = os.path.join(_ROOT, *parts)
        if os.path.isfile(path):
            return path
    return None  # not shipped beside app/: the interpreter's own fluid is imported


def run() -> None:
    package = types.ModuleType(_PACKAGE)
    package.__path__ = []  # every submodule is loaded below, never searched for
    sys.modules[_PACKAGE] = package
    for name in ("parser", "evaluator"):
        _load(f"{_PACKAGE}.{name}", os.path.join(_HERE, f"{name}.py"))
    child_env = _shipped_child_env()
    if child_env is None:
        cli = _load(f"{_PACKAGE}.cli", os.path.join(_HERE, "__main__.py"))
    else:
        # `from fluid.tools.child_env import ...` takes the leaf from sys.modules
        # without importing `fluid`; whatever entry was there, even None, is put
        # back after.
        previous = sys.modules.get(_CHILD_ENV, _MISSING)
        sys.modules[_CHILD_ENV] = _load(f"{_PACKAGE}.child_env", child_env)
        try:
            cli = _load(f"{_PACKAGE}.cli", os.path.join(_HERE, "__main__.py"))
        finally:
            if previous is _MISSING:
                del sys.modules[_CHILD_ENV]
            else:
                sys.modules[_CHILD_ENV] = previous
    cli._configure_console_encoding()
    sys.exit(cli.main())

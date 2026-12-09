"""Entry point of bin/jq and bin/jq.bat, which execute this file by path.

Hooks may run the shim with any Python 3 that has only its standard library (a
project venv's python3, or a JQ_SHIM_PYTHON without fluid installed), and that
interpreter may already have imported unrelated ``app`` or ``fluid`` packages
at startup (sitecustomize, .pth files). So nothing here is imported through
those names: the engine files are loaded by path under a private package name,
and its one fluid dependency, fluid/tools/child_env.py (standard library
only), is loaded from the file this install ships. The engine's own sources
get no bytecode written into the install tree; the standard library caches as
for any script.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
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


class _NoBytecodeLoader(importlib.machinery.SourceFileLoader):
    """Reads an existing cache but never writes one."""

    def set_data(self, path, data, *, _mode=0o666):
        pass


def _load(name: str, path: str) -> types.ModuleType:
    loader = _NoBytecodeLoader(name, path)
    spec = importlib.util.spec_from_file_location(name, path, loader=loader)
    module = sys.modules[name] = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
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
        # without importing `fluid`; any module already there is put back after.
        previous = sys.modules.get(_CHILD_ENV)
        sys.modules[_CHILD_ENV] = _load(f"{_PACKAGE}.child_env", child_env)
        try:
            cli = _load(f"{_PACKAGE}.cli", os.path.join(_HERE, "__main__.py"))
        finally:
            if previous is None:
                del sys.modules[_CHILD_ENV]
            else:
                sys.modules[_CHILD_ENV] = previous
    cli._configure_console_encoding()
    sys.exit(cli.main())

"""Entry point of bin/jq and bin/jq.bat, which put the install root on sys.path.

Hooks may run the shim with any Python 3 that has only its standard library (a
project venv's python3, or a JQ_SHIM_PYTHON without fluid installed). Its one
fluid dependency, fluid/tools/child_env.py, imports only the standard library,
so it is loaded straight from the file this install ships.
"""

import importlib.util
import os
import sys
import types

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

# Where each layout ships child_env.py, relative to the install root: a source
# checkout or update tree; the desktop bundle, whose fluid/ is the package
# itself; the Docker image, with app/ in /app and fluid/ copied to /opt/fluid.
CHILD_ENV_PATHS = (
    ("fluid", "fluid", "tools", "child_env.py"),
    ("fluid", "tools", "child_env.py"),
    ("..", "opt", "fluid", "fluid", "tools", "child_env.py"),
)


def _load_child_env() -> None:
    for parts in CHILD_ENV_PATHS:
        path = os.path.join(_ROOT, *parts)
        if os.path.isfile(path):
            break
    else:
        return  # not shipped beside app/: the interpreter's own fluid is imported
    for name in ("fluid", "fluid.tools"):
        sys.modules[name] = types.ModuleType(name)
        sys.modules[name].__path__ = []
    spec = importlib.util.spec_from_file_location("fluid.tools.child_env", path)
    module = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)


def run() -> None:
    _load_child_env()
    from app.core.jq_shim.__main__ import _configure_console_encoding, main

    _configure_console_encoding()
    sys.exit(main())

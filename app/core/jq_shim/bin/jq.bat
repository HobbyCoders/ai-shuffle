@for /f "tokens=1 delims=|" %%P in ("%JQ_SHIM_PYTHON%|python") do @"%%~P" -x "%~f0" %* & goto :eof
# Self-contained Python jq shim for cmd.exe; see bin/jq. python -x skips line 1,
# so the batch launcher must be line 1 and everything after it must be Python.
# It runs JQ_SHIM_PYTHON when set (hook_service exports sys.executable: bare
# python on Windows is often the Store stub), else python: for /f skips the
# leading "|" of an empty variable. %* stays outside any parenthesised block,
# where an unquoted ")" in a jq argument would end the block.
import os, sys, types
sys.dont_write_bytecode = True
root = os.path.realpath(__file__)
for _ in range(5):
    root = os.path.dirname(root)  # bin, jq_shim, core, app, install root
sys.path[:0] = [root, os.path.join(root, "fluid")]
import fluid
tools = sys.modules["fluid.tools"] = types.ModuleType("fluid.tools")
tools.__path__ = [os.path.join(os.path.dirname(fluid.__file__), "tools")]
from app.core.jq_shim.__main__ import _configure_console_encoding, main
_configure_console_encoding()
sys.exit(main())

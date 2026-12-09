@for /f "tokens=1 delims=|" %%P in ("%JQ_SHIM_PYTHON%|python") do @"%%~P" -x "%~f0" %* & goto :eof
# Self-contained Python jq shim for cmd.exe; see bin/jq. python -x skips line 1,
# so the batch launcher must be line 1 and everything after it must be Python.
# It runs JQ_SHIM_PYTHON when set (hook_service exports sys.executable: bare
# python on Windows is often the Store stub), else python: for /f skips the
# leading "|" of an empty variable. %* stays outside any parenthesised block,
# where an unquoted ")" in a jq argument would end the block.
import os, sys
path = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "launch.py")
with open(path, "rb") as f:
    code = compile(f.read(), path, "exec")
scope = {"__name__": "_ai_shuffle_jq_shim_launch", "__file__": path}
exec(code, scope)
scope["run"]()

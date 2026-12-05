"""Round-7 production audit — the code-mode half.

Four failures, all of them things the kernel knew and did not say:

* a kernel recycled between turns produced no signal, so the next cell raised
  a bare ``NameError: name 'Note' is not defined. Did you mean: 'None'?`` for a
  name that had worked one turn earlier (four sessions; one re-billed a 52k
  uncached prefix twice recovering from it);
* the ``SyntaxError`` hint spent 600 characters on heredocs for a cell whose
  actual fault was the tool call's own ``"}`` left on the last line;
* ``re = Read(...)`` in one cell, ``re.match`` seven hundred sequence numbers
  later, and a hint about dicts-versus-strings;
* a ``run_python`` cell declaring ``timeout: 30`` sat three hours on a hung
  browser MCP call, with no result, no TurnComplete, and a session that still
  presented as running.
"""

from __future__ import annotations


import pytest

from fluid.codemode import SubprocessKernel
from fluid.codemode.kernel import HostReply
from fluid.codemode.projection import stub_source
from fluid.tools.builtins.grep import SPEC as GREP_SPEC


async def _no_tools(name: str, kwargs: dict) -> HostReply:
    return HostReply(result="ok")


@pytest.fixture
async def kernel():
    k = SubprocessKernel()
    await k.start()
    await k.set_vfs({"Grep": stub_source(GREP_SPEC, "Grep")})
    try:
        yield k
    finally:
        await k.stop()


# ─── 1. hints the kernel can give from what it already knows ────────────────


async def test_nameerror_for_a_mounted_tool_says_the_kernel_restarted(kernel) -> None:
    result = await kernel.exec("Grep(pattern='x')", timeout=20, on_host_call=_no_tools)
    assert result.error
    assert "is a tool mounted in this kernel" in result.error
    assert "from tools import Grep" in result.error
    assert "the kernel has restarted since" in result.error


async def test_nameerror_for_an_ordinary_name_gets_no_tool_hint(kernel) -> None:
    result = await kernel.exec("undefined_thing + 1", timeout=20, on_host_call=_no_tools)
    assert result.error and "mounted in this kernel" not in result.error


async def test_syntax_hint_leads_with_the_stray_argument_envelope(kernel) -> None:
    # The exact shape of an audited session's first tool call of the day.
    result = await kernel.exec('r = 1\nprint(r)"}', timeout=20, on_host_call=_no_tools)
    assert result.error
    assert "argument envelope" in result.error
    # And it does not pay for the heredoc essay, which did not apply.
    assert "heredoc" not in result.error


async def test_shadowed_stdlib_module_is_named(kernel) -> None:
    # `re` is pre-bound; a cell rebinding it to a tool result shadows it.
    await kernel.exec("re = 'a tool result'", timeout=20, on_host_call=_no_tools)
    result = await kernel.exec("re.match('a', 'b')", timeout=20, on_host_call=_no_tools)
    assert result.error
    assert "`re` in this kernel is bound to a tool result" in result.error
    assert "import re" in result.error
    # The old hint pointed at dict-vs-str, which was not the fault.
    assert "never a dict" not in result.error


async def test_re_and_json_are_both_pre_imported(kernel) -> None:
    result = await kernel.exec(
        "print(re.match('a', 'abc').group(0), json.dumps([1]))",
        timeout=20,
        on_host_call=_no_tools,
    )
    assert not result.error
    assert "a [1]" in result.stdout


# ─── 2. a kernel that died between turns ────────────────────────────────────


async def test_a_kernel_that_died_between_turns_restores_and_says_so() -> None:
    k = SubprocessKernel()
    await k.start()
    try:
        await k.exec("kept = 41", timeout=20, on_host_call=_no_tools)
        # Kill it the way an eviction or an OOM would, between turns.
        proc = k._proc
        proc.kill()
        await proc.wait()

        result = await k.exec("kept + 1", timeout=20, on_host_call=_no_tools)
        assert not result.error, result.error
        # The checkpoint is replayed on this path now, so the value survives...
        assert result.value_repr == "42"
        # ...and the model is told the kernel is not the one it left behind.
        assert "kernel restarted since your last cell" in result.notes
        # Once said, it is not repeated on every later cell.
        again = await k.exec("kept + 2", timeout=20, on_host_call=_no_tools)
        assert again.notes == ""
    finally:
        await k.stop()


async def test_tool_imports_are_re_seeded_after_a_restart() -> None:
    """The audited NameError was for `Bash`, `Note`, `Ledger` — imported tools.

    A stub is a function in a VFS module and does not pickle as checkpoint
    data, so restoring the namespace alone left exactly the names the model
    was using undefined. The checkpoint records which stubs were imported and
    the restore re-imports them.
    """
    k = SubprocessKernel()
    await k.start()
    await k.set_vfs({"Grep": stub_source(GREP_SPEC, "Grep")})
    try:
        await k.exec(
            "from tools import Grep\nkept = 41\nGrep(pattern='x')",
            timeout=20,
            on_host_call=_no_tools,
        )
        proc = k._proc
        proc.kill()
        await proc.wait()

        result = await k.exec(
            "print(Grep(pattern='y'), kept)", timeout=20, on_host_call=_no_tools
        )
        assert not result.error, result.error
        assert "ok 41" in result.stdout
        assert "re-imported: Grep" in result.notes
    finally:
        await k.stop()


# ─── 3. a host call that never returns ──────────────────────────────────────


# ─── 4. read_tool_docs: say when the stub is probably still in context ───────

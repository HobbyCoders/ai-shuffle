"""The verification doctrine reaches a code session's compiled prompt.

Six sessions in one day shipped user-facing changes checked only against their
own fixtures, mocks or public docs; the user rejected four of them. The prompt
said nothing about what "verified" has to mean, so this block does — next to
GITHUB_BLOCK, in the cached prefix, on the code lane only.
"""

from __future__ import annotations


from app.core.provider.harness_adapter import (
    VERIFICATION_BLOCK,
    HarnessAdapter,
)
from app.core.provider.types import SessionOptions


def _compile(tmp_path, *, extra=None):
    options = SessionOptions(model="fake-model", cwd=str(tmp_path), extra=extra)
    compiled = HarnessAdapter._compile_prompt_sections(
        "AGENT PROMPT", None, options, native=True
    )
    assert compiled is not None
    return compiled


def test_a_code_session_gets_the_block(tmp_path):
    compiled = _compile(tmp_path)
    assert VERIFICATION_BLOCK in compiled.text
    assert [s for s in compiled.sections if s.text == VERIFICATION_BLOCK]

"""Budget the real host-compiled prefix, not hand-maintained prompt copies."""
from __future__ import annotations
import collections
import re

import pytest

from scripts.measure_prompt_catalog import compile_fixture, measure


def _system_text(native):
    compiled, _, _ = compile_fixture(native=native)
    return ("\n\n".join(s.text for s in compiled.sections if s.kind != "tools")
            if native else compiled.text)


# Harness prompt sections, measured by scripts/measure_prompt_catalog.py on
# its fixed owner/code fixture. Tightened in Dec 2026 from native 24,115 /
# delegated 21,874 system chars and 2,712 + 1,240 worker chars; each ceiling is
# the tightened size plus a small allowance. Raise one only for a rule that
# changes behaviour, and say which in the PR; tool-side numbers are budgeted
# separately.
SYSTEM_CEILINGS = {True: 21_400, False: 19_900}
WORKER_CEILINGS = {"subagent_role": 2_350, "checkout_receipt": 800}


@pytest.mark.parametrize("native", [True, False], ids=["native", "delegated"])
def test_harness_sections_stay_within_budget(native):
    result = measure(native=native)
    assert result["totals"]["system"] <= SYSTEM_CEILINGS[native], result["sections"]
    for name, ceiling in WORKER_CEILINGS.items():
        assert result["worker_sections"][name] <= ceiling, (name, result["worker_sections"])


@pytest.mark.parametrize("native", [True, False], ids=["native", "delegated"])
def test_harness_prompt_states_each_rule_once(native):
    """A rule restated in a second section is paid for on every model call.

    Clauses (split at sentence and clause ends) of 40+ characters must not
    repeat anywhere in the compiled system text; keep a shared rule in the one
    section where a model would look for it.
    """
    system = _system_text(native)
    paragraphs = [p.strip() for p in system.split("\n\n") if p.strip()]
    assert len(paragraphs) == len(set(paragraphs))
    clauses = collections.Counter(
        re.sub(r"\s+", " ", clause).strip()
        for clause in re.split(r"(?<=[.;:!?])\s+|\n", system)
    )
    repeated = [c for c, n in clauses.items() if n > 1 and len(c) >= 40]
    assert repeated == []


@pytest.mark.parametrize("native", [True, False], ids=["native", "delegated"])
def test_vault_guidance_has_one_owner(native):
    from app.mcp.vault_sdk import GUIDANCE

    compiled, catalog, specs = compile_fixture(native=native)
    system = ("\n\n".join(s.text for s in compiled.sections if s.kind != "tools")
              if native else compiled.text)
    combined = system + "\n\n" + "\n\n".join(text for text, _ in catalog)
    assert system.count(GUIDANCE.strip()) == 1
    assert combined.count("# Vault\n") == 1
    # What applies before any tool is touched stays in every prompt.
    for rule in (
        "Never ask for addresses, passwords, private keys, API keys, tokens",
        "OAuth client\nsecrets",
        "Never reveal private inputs or put\nsecrets in tool arguments",
        "Initial access requires card approval",
        "Folders support file tools only; commands require SSH machine grants",
        "Grants expire and are lost on restart",
        "Never use a machine grant to authorize new access, bypass a denial",
    ):
        assert rule in system, rule
    # The grant mechanics live once, in the description the model reads
    # before its first RequestChatAccess call (deferred on both legs).
    request = next(s for s in specs if s.name.endswith("__RequestChatAccess")).description
    for rule in (
        "saved IDs, kinds and owner-chosen labels, never addresses or credentials",
        "Reuse via saved_id; unrelated sessions need their own grant",
        "Local Task descendants reuse ancestor handles with unchanged scope, expiry and revocation",
        "under their own confirmation mode; never across workers",
        "Scope, expiry and revocation apply in every permission mode",
        "skip confirmation only in bypass mode",
        "otherwise each needs a one-shot card decision",
        "collect no other secret",
        "plugin-declared sign-ins are the only OAuth",
        "not a sandbox or local worker shell grant",
    ):
        assert rule in request, rule
        assert rule not in system, rule

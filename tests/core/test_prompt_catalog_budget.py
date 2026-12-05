"""Budget the real host-compiled prefix, not hand-maintained prompt copies."""
from __future__ import annotations
import pytest

from scripts.measure_prompt_catalog import compile_fixture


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

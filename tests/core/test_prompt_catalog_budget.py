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


# Tool-side ceilings (Dec 2026 tool diet). Measured chars of the docs each leg
# sends; each ceiling is the measured size plus a small allowance for text that
# varies by install. A description that grows past one is a cost every request
# (eager/loaded tiers) or every load (deferred docs) pays: trim, don't raise.
NATIVE_EAGER_TOOLS_BUDGET = 18_400  # measured 17,979; was 25,750
DELEGATED_LOADED_TOOLS_BUDGET = 5_150  # measured 4,949 JSON chars; was 7,141
# Native rendered docs of the descriptions this diet shortened; was 30,512 total.
DEFERRED_DOC_BUDGETS = {
    "mcp__chat-access__RequestChatAccess": 4_200,
    "mcp__chat-access__ChatHttpRequest": 1_550,
    "StartSession": 2_500, "Swarm": 2_200, "SendMessage": 1_850,
    "MessageSession": 1_330, "ListSessions": 1_330, "SessionSearch": 1_280,
    "SessionView": 1_480, "Ledger": 1_160,
    "mcp__builtins__GetAppErrors": 1_850, "mcp__builtins__GetAppLogs": 1_680,
}


def test_tool_docs_stay_within_their_ceilings():
    from app.core.provider.fluid_tool_bridge import NATIVE_EAGER_TOOLS
    from scripts.measure_prompt_catalog import measure

    native = measure(native=True)
    tools = native["tools"]
    eager = {name: tools[name] for name in NATIVE_EAGER_TOOLS if name in tools}
    assert sum(eager.values()) <= NATIVE_EAGER_TOOLS_BUDGET, eager
    for name, ceiling in DEFERRED_DOC_BUDGETS.items():
        assert tools[name] <= ceiling, (name, tools[name])
    delegated = measure(native=False)
    loaded = delegated["totals"]["delegated_loaded_tools"]
    assert loaded <= DELEGATED_LOADED_TOOLS_BUDGET, delegated["delegated_loaded_tools"]

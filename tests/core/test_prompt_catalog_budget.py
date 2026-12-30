"""Budget the real host-compiled prefix, not hand-maintained prompt copies."""
from __future__ import annotations
import pytest

from scripts.measure_prompt_catalog import compile_fixture


@pytest.mark.parametrize("native,model,project_max,scratch_max", [
    # ShowPage's eager docs, less the layout rules they took over from the
    # chat instructions: +492 measured (Dec 2026).
    (True, "gpt-6-luna", 39192, 38842),
    (False, "claude-haiku-4-5", 15950, 15600),
])
def test_profile_cost_and_scope(native, model, project_max, scratch_max):
    """Recurring offline eval of the assembled prefix, not a model-quality score."""
    from collections import Counter

    for scratch, ceiling in ((False, project_max), (True, scratch_max)):
        compiled, _, _ = compile_fixture(native=native, model=model, no_project=scratch)
        text = compiled.text
        assert len(text) <= ceiling
        assert text.count("# GitHub") == 1
        assert ("Worktrees share one stash stack" in text) is not scratch
        assert "`gh pr merge` and the repository's method" in text
        assert "never `--delete-branch`" in text
        # One owner: the safety section covers branch deletion everywhere.
        assert "branch deletion" in text
        assert "do not probe for a repository" in text and "`.env`" in text
        assert text.count("## Execution checks") == int(model == "gpt-6-luna")
        paragraphs = Counter(p.strip() for p in text.split("\n\n") if len(p.strip()) > 100)
        assert not [p for p, copies in paragraphs.items() if copies > 1]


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
# ShowPage joined both tiers (+1,160 rendered, +1,271 JSON); the chat
# instructions gave up 534 chars for it.
NATIVE_EAGER_TOOLS_BUDGET = 21_174  # measured 21,008; was 20,150
DELEGATED_LOADED_TOOLS_BUDGET = 7_035  # measured 7,002 JSON chars; was 5,900
# Native rendered docs of the descriptions this diet shortened; was 30,512 total.
DEFERRED_DOC_BUDGETS = {
    "mcp__chat-access__RequestChatAccess": 4_190,
    "mcp__chat-access__ChatHttpRequest": 1_500,
    "StartSession": 3_200, "Swarm": 2_300, "SendMessage": 1_980,
    "MessageSession": 1_580, "ListSessions": 1_360, "SessionSearch": 1_450,
    "SessionView": 1_390, "Ledger": 1_280,
    "mcp__builtins__GetAppErrors": 1_650, "mcp__builtins__GetAppLogs": 1_550,
}


@pytest.mark.parametrize("native", [True, False], ids=["native", "delegated"])
def test_planning_and_sizing_have_one_owner_and_no_numeric_targets(native):
    from fluid.tools.fragments import DELEGATION_SIZING

    compiled, _, specs = compile_fixture(native=native)
    assert compiled.text.count(DELEGATION_SIZING) == 1
    assert compiled.text.count("when tracking progress or dependencies would help") == 1
    assert "~5+ real steps" not in compiled.text
    assert "one browser_navigate" not in compiled.text


@pytest.mark.parametrize("native", [True, False], ids=["native", "delegated"])
def test_schedulers_explain_actual_budget_enforcement(native):
    _, _, specs = compile_fixture(native=native)
    for name in ("createAutomation", "updateAutomation", "CronCreate"):
        spec = next(s for s in specs if s.name.endswith("__" + name))
        properties = spec.input_schema["properties"]
        assert "not a hard spending cap" in properties["max_cost_per_run"]["description"]
        if name == "CronCreate":
            assert "max_turns" not in properties
            assert "one model call" in spec.description and "createAutomation" in spec.description
        else:
            limit = properties["max_turns"]["description"]
            assert "counts model calls" in limit and "text only" in limit
            assert "Delegated CLIs do not enforce" in limit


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


# Rules a shortened description must keep (Dec 2026 tool diet review). Each
# phrase prevents a wrong call; a size win never pays for losing one. Checked
# in the description plus its parameter descriptions, on every leg that sends
# the tool (keys are bare tool names; "native"/"delegated" limit a leg).
TOOL_RULE_PHRASES = {
    # Stated here, not in the result: a code-mode cell need not print that, and
    # connectors, voice and notifications deliver only the reply's text.
    "ShowPage": ("Some readers get only your text", "state the answer and its key numbers"),
    "StartSession": (
        "Started on this worker from a Git branch",
        "it never works in your checkout and cannot switch your branch",
        "never your branch or worktree",
        "ambiguous name needs an exact model id",
        "explicit providers stay scoped",
        "Remote starts also validate the receiving worker's own eligibility",
        "not API sessions",
        "Use a stable request_id and reuse it on retries",
    ),
    "SendMessage": (
        "Follow the system's verified-delegation rules",
        "block or would block",
        "Do not quote work the user already sees",
    ),
    "MessageSession": ("verified-delegation rules", "no parallel recipient turn starts",
                       "next eligible normal steering boundary", "pinned Agent cannot receive peer messages",
                       "Use a stable request_id for this message and reuse it on retries"),
    "ListSessions": ("Snoozed chats (snoozed_until) return to Active on their own",
                     "'settled' omits them"),
    "RequestChatAccess": (
        "never private connection details",
        "machine hints use only host/port/username",
        "commands run only on SSH machine grants",
        "Omit for other kinds",
        "known absolute path on the owning worker",
    ),
    "AskUser": (
        "batch a task's independent decisions",
        "ask a dependent one after its prerequisite is answered",
        "end your turn only when blocked",
        "Do not use it for facts a tool could establish",
        "Users can always answer in their own text",
    ),
    "Bash": ("the program with what it ran", "run it bare", "`out or fallback`",
             "Working directory for this command"),
    ("Monitor", "native"): (
        "Continue useful disjoint work; inspect completion before reporting",
        "Use for work worth overlapping",
        "Prefer it for waits over a few seconds",
        "use a self-terminating job wait subcommand when available",
        "API watches should survive one failed request",
        "No polling",
        "do not start a Monitor then wait yourself: end the turn",
        "never a reason to wait in Bash",
        "cap the total wait",
    ),
    ("Monitor", "delegated"): (
        "TaskOutput returns the last 150 lines",
        "never in a foreground Bash call",
        "User Stop ends the session's background work",
        "Working directory for this command",
    ),
    "SessionView": ("text_offset=0 starts one message", "the returned text_offset continues it",
                    "verify current files"),
    "SessionSearch": ("Scoped to this project by default",),
    "Task": (
        "Dispatches run in the background unless mode='sync'",
        "blocks this turn until the report",
        "in ONE cell",
        "subagent default on the Agents page",
    ),
    "Swarm": ("each worker keeps the normal dispatch and permissions",
              "For long reports, ask for concise findings and artifact paths"),
    "Remember": ("kept until they change it", "saving renews"),
    "Skill": ("An unknown name returns the known skills",),
    "Grep": ("ripgrep when installed", "an error naming the construct"),
    ("Grep", "native"): ("Always prefer it over grep/rg through Bash",),
    ("Write", "native"): ("do not leave the content only in reasoning",),
    "Glob": ("an error naming the construct",),
    "Edit": ("A uniform indentation offset or copied line-number prefix is corrected and reported",
             "other mismatches fail with a diagnostic"),
    "Plan": ("1-64 ASCII letters, digits, _ or -, starting with an ASCII letter or digit",
             "required when blocked", "last 64 receipts"),
    "WebFetch": ("the first fetch to a new domain may ask the user",
                 "an always-allow covers that domain for the session"),
    "WebSearch": ("the query goes to DuckDuckGo",),
    "CreateWatch": ("A duty stays on this worker", "A watch has no budget of its own"),
    "DeployStatus": ("source_checkouts are this worker's local checkouts",
                     "with the TARGET worker's runtime revision"),
    "TaskOutput": ("full=true (the whole buffer)",),
    "Ledger": ("(section + text)",),
    "GetAppErrors": ("url and status_code when available",
                     "`truncated` flags clipped traces or omitted entries",
                     "page a clipped trace with error_id"),
    "GetAppLogs": ("AI Shuffle's own live runtime log",),
}


@pytest.mark.parametrize("native", [True, False], ids=["native", "delegated"])
def test_shortened_tool_descriptions_keep_their_rules(native):
    import json

    leg = "native" if native else "delegated"
    _, _, specs = compile_fixture(native=native)
    texts = {
        spec.name.split("__")[-1]: spec.description + json.dumps(spec.input_schema, ensure_ascii=False)
        for spec in specs
    }
    checked = 0
    for key, phrases in TOOL_RULE_PHRASES.items():
        name, only = key if isinstance(key, tuple) else (key, None)
        if only not in (None, leg) or name not in texts:
            continue
        checked += 1
        for phrase in phrases:
            assert phrase in texts[name], (leg, name, phrase)
    # Both legs send most of these; a fixture change that silently drops
    # them would otherwise pass this test by checking nothing.
    assert checked >= (26 if native else 18), checked

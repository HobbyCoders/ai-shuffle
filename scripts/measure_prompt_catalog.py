"""Measure shipped owner/code prompt text without a model, database or MCP call.

Run: PYTHONPATH=fluid python scripts/measure_prompt_catalog.py [--json]
The fixed fixture uses actual host factories, registry bridging and compilation.
Installation-specific files/rosters and external browser handshakes are excluded.
Both eager code-mode text and the full discoverable catalog are reported; the
latter is a size ceiling, NOT a claim that deferred schemas are sent each call.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import ExitStack
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "fluid")]


def compile_fixture(*, native=True, environment_text=None, leg=None, disallowed_tools=None,
                    full_system=False, worker=False, workspace_card=None,
                    browser_server=None, tool_allowlist=None):
    """Compile the fixed owner fixture on one engine path.

    ``leg`` ("native", "claude", "antigravity") overrides ``native``;
    ``full_system`` sends the base as the profile's whole system prompt
    instead of a preset-shape append; ``disallowed_tools`` is the deny list;
    ``worker`` compiles the same surface as a Task worker (role block added);
    ``workspace_card`` is the session's "# Workspace facts" text;
    ``browser_server`` names a connected server serving the six browser tools
    (native and Antigravity: host-connected on the app registry; claude: in
    the CLI's MCP map); ``tool_allowlist`` restricts the session surface.
    Presence tests (tests/core/test_prompt_plan.py) vary these; the budget
    measures the defaults.
    """
    leg = leg or ("native" if native else "claude")
    native = leg == "native"
    from app.core import agent_provider_models as agents
    from app.core.config import settings
    from app.core.provider import harness_adapter as ha
    from app.core.provider.types import SessionOptions
    from app.core.environment import DEFAULT_SECURITY_INSTRUCTIONS
    from app.mcp.app_config_sdk import APP_CONFIG_SYSTEM_PROMPT, create_app_config_server
    from app.mcp.builtin_tools import create_builtin_tools_server
    from app.mcp.vault_sdk import GUIDANCE, create_vault_server
    from app.mcp.ai_tools_sdk import create_ai_tools_server
    from fluid.codemode.projection import Projection

    # Freeze only installation inputs, never descriptions, schemas or compilers.
    with ExitStack() as stack:
        fixed = {
            "app.db.database.get_all_profiles": [],
            "app.core.claude_auth_mode.current_mode": "subscription",
            "app.core.claude_cli_models.disabled_models": [],
            "app.core.agent_provider_models.available_subagents": [
                agents.SubagentTarget("helper", "Helper", "Implement and test code.", "sonnet")],
            "app.core.agent_provider_models.caller_subagents_disabled": False,
            "app.core.agent_provider_models.task_model_choices": ("Claude", []),
            "app.core.agent_provider_models.task_worker_property": None,
            "app.core.subagent_default.effective": SimpleNamespace(model="sonnet"),
            "app.core.model_override.owner_memories": [],
            "app.core.task_dispatch._is_worker_session": worker,
            "app.core.task_dispatch.caller_chain": ("root", "root", 1),
            "app.mcp.builtin_tools._discover_agent_registry": {},
            "fluid.context.agents.discover_agents": [],
            "fluid.context.compiler.build_instruction_blocks": [],
            "fluid.context.compiler.discover_skills": [],
            "fluid.context.compiler.environment_block": (environment_text if environment_text is not None else
                "# Environment\nWorking directory: /fixture\nPlatform: linux"),
            "app.core.provider.harness_adapter._agent_context": (None, {}),
            "app.core.provider.harness_adapter._learned_guidance_blocks": (),
            "app.core.provider.harness_adapter._recall_backend_available": True,
            "app.core.provider.harness_adapter._delegated_instructions_block": None,
            "app.core.provider.harness_adapter._delegated_fluid_skills_block": None,
            "app.core.provider.harness_adapter._cli_ships_search_tools": False,
            "app.core.fal_credential.is_enabled": False,
        }
        for name, value in fixed.items():
            stack.enter_context(patch(name, return_value=value))
        # Render for the platform the environment block declares, not the
        # test host's: Bash's Windows notes would otherwise move the budget.
        stack.enter_context(patch("fluid.tools.builtins.bash.HOST_IS_WINDOWS", False))
        stack.enter_context(patch.object(type(settings), "managed_database_available", return_value=True))
        # Fail closed if a future factory starts consulting the live database.
        db_guard = stack.enter_context(patch("app.db.base.get_connection", side_effect=AssertionError("offline fixture opened DB")))
        for name, value in {"task_tool_max_workers": 64, "task_tool_max_depth": 5,
                            "subagent_max_concurrent_per_session": 0,
                            "task_worker_max_per_provider": 0}.items():
            stack.enter_context(patch.object(settings, name, value))
        servers = {
            # Antigravity keeps the park sentence on Monitor/Swarm (query_options).
            "builtins": create_builtin_tools_server(is_admin=True, cwd="/fixture", workflow_guidance=True,
                                                    park_in_prompt=leg != "antigravity"),
            "app-config": create_app_config_server(is_admin=True),
            "chat-access": create_vault_server("fixture"),
            "ai-tools": create_ai_tools_server(dict.fromkeys((
                "image_generation", "image_editing", "image_reference", "video_generation",
                "image_to_video", "video_with_audio", "text_to_3d", "image_to_3d",
                "audio_generation", "audio_to_audio"), True), "/fixture/tools"),
        }
        assert all(servers.values()), "A bundled tool factory returned no catalog"
        options = SessionOptions(model="gpt-5", cwd="/fixture", mcp_servers=servers,
            setting_sources=[], disallowed_tools=disallowed_tools,
            tool_allowlist=tool_allowlist, extra={"automatic_workflows": True, "github_connected": True,
                                       "app_session_id": "app-sess"})
        adapter = ha.HarnessAdapter()
        adapter._options = options
        registry = asyncio.run(adapter._build_registry(options, native=native))
        host_servers, external_servers = (), None
        if browser_server and leg == "claude":
            external_servers = {browser_server: {"type": "stdio", "command": "browser-mcp"}}
        elif browser_server:
            registry.register_inproc(_fake_browser_server(browser_server))
            host_servers = (browser_server,)
        specs = registry.list_tools(loaded_only=False)
        # This is the full owner surface, not a cheaper stateless fixture.
        # Keep Plan present exactly once and lazy on both harness legs.
        assert sum(spec.name == "Plan" for spec in specs) == 1
        if native:
            assert "Plan" in {spec.name for spec in registry.deferred_tools()}
        else:
            # The CLI bridge, not this in-process registry, owns lazy schemas.
            from app.core.provider.fluid_tool_bridge import delegated_bridge_deferred
            deferred = delegated_bridge_deferred()
            assert deferred is not None and deferred("Plan")
        projection = Projection(specs, deferred=[s.name for s in registry.deferred_tools()])
        codemode = SimpleNamespace(_projection=lambda: projection)
        base = "\n\n".join(("You are a coding assistant.", DEFAULT_SECURITY_INSTRUCTIONS,
                               APP_CONFIG_SYSTEM_PROMPT, GUIDANCE))
        system, append = (base, None) if full_system else (None, base)
        if native:
            compiled = ha.HarnessAdapter._compile_prompt_sections(
                base, None, options, code_mode=True, codemode=codemode, registry=registry,
                workspace_card=workspace_card)
        elif leg == "antigravity":
            # ``agy acp`` takes only an append: the profile text, then the app's.
            appended = ha._delegated_append_text(append, options, registry,
                                                 workspace_card=workspace_card,
                                                 host_servers=host_servers)
            compiled = SimpleNamespace(
                text="\n\n".join(part for part in (system, appended) if part))
        elif full_system:
            compiled = SimpleNamespace(text=ha.HarnessAdapter._compile_prompt(
                system, None, options, registry=registry, workspace_card=workspace_card,
                external_servers=external_servers))
        else:
            # The claude CLI's --system-prompt for a preset-shape profile (no
            # base; its append rides as a block): the actual host compile path.
            compiled = SimpleNamespace(text=ha.HarnessAdapter._compile_prompt(
                None, base, options, registry=registry, workspace_card=workspace_card,
                external_servers=external_servers))
        assert compiled is not None and compiled.text, "Prompt compilation failed"
        db_guard.assert_not_called()
        full = ha._code_mode_tool_sections(codemode, deferred=frozenset(), registry=registry)
        return compiled, full, specs


def _fake_browser_server(name):
    """An in-process stand-in for the browser MCP under ``name``: the six
    verification tools, never called."""
    tools = [SimpleNamespace(
        name=leaf, description=f"Fixture {leaf}.", risk="safe",
        input_schema={"type": "object", "properties": {}},
        as_handler=lambda: (lambda *_a, **_k: None),
    ) for leaf in ("browser_navigate", "browser_snapshot", "browser_eval",
                   "browser_act", "browser_screenshot", "browser_resize")]
    return SimpleNamespace(name=name, tools=tools)


def measure_worker_sections():
    """Fixed Task role and checkout receipt, sent on either harness leg."""
    from app.core import task_dispatch
    from app.core.config import settings
    from app.core.worker_checkout import WorkerCheckout
    with patch.object(task_dispatch, "_is_worker_session", return_value=True), \
         patch.object(task_dispatch, "caller_chain", return_value=("root", "root", 1)), \
         patch.object(settings, "task_tool_max_depth", 5):
        # The owner fixture's surface has Task and Monitor, so its prompt
        # carries "# Background work" and the role omits the park fallback.
        role = task_dispatch.subagent_system_prompt("fixture", background_block=True)
    receipt = WorkerCheckout("/fixture/worker", "chore/fixture", "0" * 40,
                             "fixture-project", "main").instructions()
    return {"subagent_role": len(role), "checkout_receipt": len(receipt)}


def measure(*, native=True):
    import re
    compiled, full, specs = compile_fixture(native=native)
    # Split combined base/workflow blocks at their existing headings, preserving
    # order and every character. Separators count toward the aggregate totals.
    system = ("\n\n".join(s.text for s in compiled.sections if s.kind != "tools")
              if native else compiled.text)
    sections = {}
    for index, text in enumerate(re.split(r"(?m)(?=^#{1,2} )", system)):
        if text:
            sections[f"{index:02d} {text.splitlines()[0]}"] = len(text)
    tools = {name: len(text) for text, name in full}
    full_text = system + "\n\n" + "\n\n".join(text for text, _ in full)
    totals = {"system": len(system), "full_catalog": sum(tools.values()) + 2 * (len(tools) - 1),
              "combined_full": len(full_text), "compiled_eager": len(compiled.text)}
    result = {"sections": sections, "tools": tools, "totals": totals, "tool_count": len(specs),
              "worker_sections": measure_worker_sections()}
    if not native:
        # What the CLI loads from the bundled bridge on every request: each
        # always-loaded tool as name + description + JSON schema. The CLI's
        # own preset prompt and tools are not ours and are not measured here.
        from app.core.provider.fluid_tool_bridge import delegated_bridge_deferred
        deferred = delegated_bridge_deferred() or (lambda _name: False)
        loaded = {s.name: len(json.dumps({
            "name": "mcp__fluid_bundled__" + s.name, "description": s.description,
            "input_schema": s.input_schema})) for s in specs if not deferred(s.name)}
        result["delegated_loaded_tools"] = loaded
        totals["delegated_loaded_tools"] = sum(loaded.values())
        totals["delegated_deferred_names"] = sum(
            len("mcp__fluid_bundled__" + s.name) + 1 for s in specs if deferred(s.name))
    # No tokenizer/provider dependency: these are explicitly chars/4 estimates,
    # not billed input tokens. Keep per-section/per-tool counts reproducible.
    result["estimated_tokens_chars_div_4"] = {
        group: {name: (chars + 3) // 4 for name, chars in result[group].items()}
        for group in ("sections", "tools", "totals", "worker_sections")
    }
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--delegated", action="store_true",
                        help="Measure host append only; the CLI owns its preset and schemas")
    args = parser.parse_args()
    result = measure(native=not args.delegated)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print("Fixture: owner code chat; bundled builtins/app-config/chat-access/ai-tools; no external MCPs")
        print("Characters / approximate tokens (chars/4; not provider billing):")
        for group in ("sections", "tools", "delegated_loaded_tools", "worker_sections", "totals"):
            if group not in result:
                continue
            print(f"\n{group}")
            for name, count in result[group].items():
                print(f"{name}: {count:,} chars / {count / 4:,.1f} tokens")


if __name__ == "__main__":
    main()

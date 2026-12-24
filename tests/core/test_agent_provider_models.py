"""Provider-scoped subagent roster and Task-contract tests."""

from types import SimpleNamespace

from app.core.agent_provider_models import (
    ANY_PROVIDER_KEY,
    NATIVE_PROVIDER_KEY,
    VOICE_PROVIDER_KEY,
    available_subagents,
    available_voice_subagents,
    build_task_contract,
    decode_subagent_binding,
    file_subagent_targets,
    model_for_provider,
    normalized_provider_models,
    parent_subagent_guidance,
    resolve_subagent,
)


def test_legacy_binding_is_provider_local():
    native = {"model": "sonnet"}
    openai = {"provider": "openai-row", "model": "gpt-5"}

    assert normalized_provider_models(native) == {NATIVE_PROVIDER_KEY: "sonnet"}
    assert model_for_provider(native, None) == "sonnet"
    assert model_for_provider(native, "openai-row") is None
    assert model_for_provider(openai, "openai-row") == "gpt-5"
    assert model_for_provider(openai, None) is None


def test_explicit_assignments_preserve_legacy_default():
    config = {
        "provider": "openai-row",
        "model": "gpt-default",
        "provider_models": {
            NATIVE_PROVIDER_KEY: "opus",
            "openai-row": "gpt-worker",
            "": "ignored",
        },
    }

    assert normalized_provider_models(config) == {
        NATIVE_PROVIDER_KEY: "opus",
        "openai-row": "gpt-worker",
    }


def test_one_model_for_every_provider_yields_to_a_provider_entry():
    config = {
        "model": "opus",  # legacy: retired by the entry that covers every provider
        "provider_models": {ANY_PROVIDER_KEY: "haiku", "provider-1": "gpt-worker"},
    }

    assert model_for_provider(config, "provider-1") == "gpt-worker"
    assert model_for_provider(config, "provider-2") == "haiku"
    assert model_for_provider(config, None) == "haiku"


def test_native_roster_applies_allowlist_and_excludes_self(mock_db):
    from app.db import database

    database.create_profile(
        "caller",
        "Caller",
        None,
        {"model": "opus", "enabled_agents": ["native-helper", "openai-only"]},
    )
    database.create_profile(
        "native-helper",
        "Native Helper",
        "Checks native work",
        {"model": "sonnet"},
    )
    database.create_profile(
        "openai-only",
        "OpenAI Only",
        None,
        {"provider": "openai-row", "model": "gpt-5"},
    )
    database.create_profile("unlisted", "Unlisted", None, {"model": "haiku"})

    roster = available_subagents("caller", None)

    # openai-only has no native assignment: it is listed (#1827) but has no
    # model until the owner sets a subagent default, and never the session's.
    assert [target.id for target in roster] == ["native-helper", "openai-only"]
    assert roster[0].model == "sonnet"
    assert roster[0].model_source == "pin"
    assert (roster[1].model, roster[1].model_source) == ("", "unset")


def test_provider_roster_rejects_uncurated_assignment(mock_db, monkeypatch):
    from app.db import database

    database.create_profile("caller", "Caller", None, {"model": "sonnet"})
    database.create_profile(
        "good",
        "Good",
        None,
        {"provider_models": {"provider-1": "gpt-5"}},
    )
    database.create_profile(
        "stale",
        "Stale",
        None,
        {"provider_models": {"provider-1": "removed-model"}},
    )
    monkeypatch.setattr(
        database,
        "get_model_provider",
        lambda *args, **kwargs: {"id": "provider-1", "enabled": True},
    )

    def validate(_provider_id, model, **kwargs):
        return SimpleNamespace(ok=model == "gpt-5")

    monkeypatch.setattr("app.core.provider_agent.validate_provider_model", validate)

    roster = available_subagents("caller", "provider-1")

    # An agent whose own assignment is stale is dropped, not sent to the default.
    assert "stale" not in {target.id for target in roster}
    pinned = [target for target in roster if target.model_source == "pin"]
    assert [(target.id, target.model) for target in pinned] == [("good", "gpt-5")]
    assert pinned[0].provider_pinned is False
    assert pinned[0].provider_id is None


def test_mapped_agent_survives_creation_of_unmapped_agent(mock_db, monkeypatch):
    """Provider composites are decoded before validation, even after CRUD."""
    import asyncio
    import json
    from app.db import database
    from app.mcp.config_subagents import _create_subagent_tools

    database.create_profile("caller", "Caller", None, {"model": "opus"})
    database.create_profile("mapped", "Mapped", None, {
        "provider_models": {"provider-1": "prov:provider-1:gpt-worker"},
    })
    monkeypatch.setattr(database, "get_model_provider", lambda *a, **kw: {
        "id": "provider-1", "enabled": True,
    })
    # A composite passed directly to the provider validator would be rejected.
    monkeypatch.setattr("app.core.provider_agent.validate_provider_model",
                        lambda provider, model, **kw: SimpleNamespace(ok=model == "gpt-worker"))
    before = available_subagents("caller", "provider-1")
    assert [(t.id, t.model) for t in before if t.id == "mapped"] == [("mapped", "gpt-worker")]
    create = next(t for t in _create_subagent_tools(is_admin=True) if t.name == "createSubagent")
    response = asyncio.run(create.handler({
        "name": "Unmapped", "description": "New agent", "prompt": "Check changes",
    }))
    assert json.loads(response["content"][0]["text"])["success"]
    after = {t.id: t for t in available_subagents("caller", "provider-1")}
    assert {"mapped", "unmapped"} <= after.keys()
    assert after["mapped"].model == "gpt-worker"
    assert after["mapped"].model_source == "pin"
    assert after["unmapped"].model_source == "unset"


def test_disabled_provider_has_no_roster(mock_db, monkeypatch):
    from app.db import database

    database.create_profile("caller", "Caller", None, {"model": "sonnet"})
    database.create_profile(
        "helper",
        "Helper",
        None,
        {"provider_models": {"disabled-row": "gpt-5"}},
    )
    monkeypatch.setattr(
        database,
        "get_model_provider",
        lambda *args, **kwargs: {"id": "disabled-row", "enabled": False},
    )

    assert available_subagents("caller", "disabled-row") == ()


def test_task_contract_is_roster_bound_and_offers_claude_models_natively(mock_db):
    from app.db import database

    database.create_profile("caller", "Caller", None, {"model": "opus"})
    database.create_profile(
        "reviewer",
        "Reviewer",
        "Reviews correctness and risk.",
        {"model": "sonnet"},
    )

    contract = build_task_contract("caller", None)

    assert "enum" not in contract.input_schema["properties"]["agent"]
    assert "reviewer" in {target.id for target in contract.targets}
    assert contract.input_schema["properties"]["base_commit"]["pattern"] == "^(?:[0-9a-f]{40}|[0-9a-f]{64})$"
    # Task's model takes any model the user asked for (#1830): a checked
    # string, never an enum of every provider's models.
    assert "enum" not in contract.input_schema["properties"]["model"]
    from fluid.tools.builtins.session_orchestration import EFFORT_PROPERTY, start_session_spec
    from fluid.tools.builtins.swarm import input_schema
    assert contract.input_schema["properties"]["effort"] == EFFORT_PROPERTY
    assert start_session_spec().input_schema["properties"]["effort"] == EFFORT_PROPERTY
    assert input_schema()["properties"]["tasks"]["items"]["properties"]["effort"] == EFFORT_PROPERTY
    from app.core import subagent_default
    subagent_default.write("sonnet")
    contract = build_task_contract("caller", None)
    assert "enum" not in contract.input_schema["properties"]["model"]
    assert "subagent" in contract.description.lower()
    assert "reviewer" in contract.description
    assert "sonnet" in contract.description
    guidance = parent_subagent_guidance()
    assert "# Subagent delegation" in guidance
    assert "Use only the agent IDs in Task's roster" in guidance
    assert "never fabricate an id or fall back to the default after a refusal" in guidance
    assert "Pass a model name exactly as the user gave it, even if the roster lacks it" in guidance
    from app.core.agent_provider_models import _SWARM_ROUTING, _WORKTREE_RULES
    from fluid.tools.fragments import (
        DELEGATION_SIZING, SUBAGENT_WORKTREE_GUIDANCE, SWARM_ROUTING, SWARM_SCOPE_RULES,
    )

    # The app prompt carries short routing and checkout rules once; Swarm's
    # scope rules ride its own docs (harness_adapter._install_task_contract).
    app_contract = build_task_contract("caller", None, workflow_guidance=True)
    for rule in (_SWARM_ROUTING, _WORKTREE_RULES, DELEGATION_SIZING):
        assert (guidance + app_contract.description).count(rule) == 1
    for rule in (SWARM_SCOPE_RULES, SWARM_ROUTING, SUBAGENT_WORKTREE_GUIDANCE):
        assert rule not in guidance
    # Standalone contracts have no such prompt and keep the full fragments.
    for rule in (SWARM_ROUTING, SUBAGENT_WORKTREE_GUIDANCE):
        assert contract.description.count(rule) == 1
        assert rule not in app_contract.description
    assert _SWARM_ROUTING not in parent_subagent_guidance(swarm_available=False)
    assert _WORKTREE_RULES not in parent_subagent_guidance(task_available=False)


def test_task_contract_includes_file_subagents_without_shadowing_db_agents(mock_db):
    from app.db import database

    database.create_profile("caller", "Caller", None, {"model": "opus"})
    database.create_profile("reviewer", "Reviewer", None, {"model": "sonnet"})
    definitions = {
        "researcher": {
            "name": "researcher",
            "description": "Reads the workspace before reporting.",
        },
        "reviewer": {
            "name": "Reviewer",
            "description": "Must not shadow the DB profile.",
        },
    }

    contract = build_task_contract(
        "caller",
        None,
        file_subagent_targets(definitions, "opus"),
    )

    target_models = {target.id: target.model for target in contract.targets}
    assert target_models["reviewer"] == "sonnet"
    assert target_models["researcher"] == "opus"
    assert [target.id for target in contract.targets].count("reviewer") == 1


def test_task_contract_limits_are_ceilings_after_sizing_guidance(mock_db, monkeypatch):
    """Issue #1606: the real numbers must read as safety ceilings, never as a
    worker count to plan for. The sizing rules come first and set the count;
    the limits follow, framed as ceilings that are not targets."""
    import re

    from app.core import config as cfg
    from app.db import database
    from fluid.tools.fragments import DELEGATION_SIZING

    database.create_profile("caller", "Caller", None, {"model": "opus"})
    database.create_profile("helper", "Helper", None, {"model": "sonnet"})
    monkeypatch.setattr(cfg.settings, "task_tool_max_workers", 64)
    monkeypatch.setattr(cfg.settings, "subagent_max_concurrent_per_session", 48)
    monkeypatch.setattr(cfg.settings, "task_tool_max_depth", 5)
    monkeypatch.setattr(cfg.settings, "task_worker_max_per_provider", 0)

    description = build_task_contract("caller", None).description

    assert DELEGATION_SIZING in description
    assert "Host safety ceilings (from configuration):" in description
    assert "not targets or a recommended worker count" in description
    assert description.index(DELEGATION_SIZING) < description.index("Host safety ceilings")
    # Each configured number appears once, and only as a bound ("at most N").
    for value in ("64", "48"):
        assert len(re.findall(rf"\b{value}\b", description)) == 1
        assert re.search(rf"\bat most {value}\b", description)
    for phrase in ("up to 64", "use 64", "spin up", "aim for", "as many as",
                   "recommended number", "you can run"):
        assert phrase not in description.lower()


def test_background_default_targets_lose_the_mode_parameter(mock_db):
    """R4(b): when every reachable target is read-only the model cannot
    pass mode at all — the key is simply not in the schema."""
    from app.db import database

    database.create_profile(
        "caller",
        "Caller",
        None,
        {
            "model": "opus",
            "agent_invoke_mode": "custom",
            "enabled_agents": ["explorer"],
        },
    )
    database.create_profile(
        "explorer",
        "Explorer",
        None,
        {"model": "sonnet", "allowed_tools": ["Read", "Grep", "Glob"]},
    )

    contract = build_task_contract("caller", None)

    assert [t.background_default for t in contract.targets] == [True]
    assert "mode" not in contract.input_schema["properties"]
    assert "there is no mode parameter" in contract.description


def test_mixed_roster_keeps_mode_and_names_the_targets_that_ignore_it(mock_db):
    from app.db import database

    database.create_profile(
        "caller",
        "Caller",
        None,
        {
            "model": "opus",
            "agent_invoke_mode": "custom",
            "enabled_agents": ["explorer", "editor"],
        },
    )
    database.create_profile(
        "explorer",
        "Explorer",
        None,
        {"model": "sonnet", "allowed_tools": ["Read", "Grep", "Glob"]},
    )
    database.create_profile(
        "editor",
        "Editor",
        None,
        {"model": "sonnet", "allowed_tools": ["Read", "Edit"]},
    )

    contract = build_task_contract("caller", None)
    flags = {t.id: t.background_default for t in contract.targets}
    assert flags == {"explorer": True, "editor": False}

    mode = contract.input_schema["properties"]["mode"]
    assert mode["enum"] == ["sync", "background"]
    # #408: background is the default for every agent; sync is opt-in and a
    # sync worker at the time limit moves rather than being re-dispatched.
    assert "sync for every other agent" not in mode["description"]
    assert "never re-dispatch it" in mode["description"]
    assert "cannot take a single further step" in mode["description"]
    assert "blocks this turn until the report" in mode["description"]
    # The background default is stated once, in the description the mode
    # parameter belongs to.
    assert (
        "Dispatches run in the background unless mode='sync' (which waits for the report)"
        in contract.description
    )
    assert "explorer" in mode["description"]
    assert "always run in the background and ignore mode" in contract.description


def test_file_agent_tools_frontmatter_sets_the_background_default(mock_db):
    definitions = {
        "researcher": {
            "name": "researcher",
            "description": "Reads before reporting.",
            "tools": ["Read", "Grep", "Glob"],
        },
        "builder": {
            "name": "builder",
            "description": "Writes code.",
            "tools": ["Read", "Write"],
        },
        "inheritor": {"name": "inheritor", "description": "No tools declared."},
    }

    flags = {
        target.id: target.background_default
        for target in file_subagent_targets(definitions, "opus")
    }

    assert flags == {"researcher": True, "builder": False, "inheritor": False}


def test_resolve_subagent_never_escapes_roster(mock_db):
    from app.db import database

    database.create_profile("caller", "Caller", None, {"model": "opus"})
    database.create_profile("helper", "Helper", None, {"model": "sonnet"})
    roster = available_subagents("caller", None)

    target, error = resolve_subagent("Helper", roster)
    assert error is None and target and target.id == "helper"

    target, error = resolve_subagent("not-configured", roster)
    assert target is None
    assert "current provider" in error


def test_duplicate_subagent_names_require_an_id(mock_db):
    from app.db import database

    database.create_profile("caller", "Caller", None, {"model": "opus"})
    database.create_profile("helper-a", "Helper", None, {"model": "sonnet"})
    database.create_profile("helper-b", "Helper", None, {"model": "haiku"})
    roster = available_subagents("caller", None)

    target, error = resolve_subagent("Helper", roster)

    assert target is None
    assert "ambiguous" in error
    assert "helper-a" in error and "helper-b" in error


# ─── voice roster ─────────────────────────────────────────────────────────────


def test_voice_roster_is_the_voice_assigned_agents(mock_db, monkeypatch):
    from types import SimpleNamespace
    from app.core import provider_agent as pa
    from app.db import database

    database.create_profile("plain", "Plain", None, {"model": "opus"})
    database.create_profile(
        "native-voice", "Native Voice", "Helps by voice",
        {"provider_models": {NATIVE_PROVIDER_KEY: "opus", VOICE_PROVIDER_KEY: "sonnet"}},
    )
    database.create_model_provider(
        provider_id="row-1", name="Row", provider_type="openrouter",
        base_url="https://x", auth_token="k", enabled=True,
    )
    database.create_profile(
        "bound-voice", "Bound Voice", None,
        {"provider_models": {VOICE_PROVIDER_KEY: "prov:row-1:meta/llama"}},
    )
    database.create_profile(
        "missing-provider", "Missing", None,
        {"provider_models": {VOICE_PROVIDER_KEY: "prov:nope:m"}},
    )
    database.create_profile(
        "read-only", "Explorer", None,
        {"provider_models": {VOICE_PROVIDER_KEY: "haiku"}, "allowed_tools": ["Read", "Grep"]},
    )
    monkeypatch.setattr(
        pa, "validate_provider_model", lambda *a, **kw: SimpleNamespace(ok=True),
    )

    roster = available_voice_subagents()
    by_id = {t.id: t for t in roster}
    assert list(by_id) == ["bound-voice", "read-only", "native-voice"]
    assert all(t.provider_pinned for t in roster)
    assert by_id["native-voice"].provider_id is None
    assert by_id["native-voice"].model == "sonnet"
    assert by_id["bound-voice"].provider_id == "row-1"
    assert by_id["bound-voice"].model == "meta/llama"
    assert by_id["read-only"].background_default is True

    # The voice key never leaks into a provider-scoped roster.
    assert model_for_provider(
        {"provider_models": {VOICE_PROVIDER_KEY: "sonnet"}}, None
    ) is None
    assert available_voice_subagents(exclude_profile_id="native-voice") and \
        "native-voice" not in {t.id for t in available_voice_subagents("native-voice")}


def test_voice_roster_drops_a_disabled_provider(mock_db):
    from app.db import database

    database.create_model_provider(
        provider_id="row-off", name="Off", provider_type="openrouter",
        base_url="https://x", auth_token="k", enabled=False,
    )
    database.create_profile(
        "off-voice", "Off Voice", None,
        {"provider_models": {VOICE_PROVIDER_KEY: "prov:row-off:m"}},
    )
    assert available_voice_subagents() == ()


def test_decode_subagent_binding_shapes():
    assert decode_subagent_binding("__native__", "sonnet") == (None, "sonnet")
    assert decode_subagent_binding("__native__", "prov:row-1:meta/llama:free") == (
        "row-1",
        "meta/llama:free",
    )
    # New UI: a Claude alias under a provider key is the native leg.
    assert decode_subagent_binding("openai-row", "sonnet") == (None, "sonnet")
    assert decode_subagent_binding("openai-row", "claude-opus-4-7") == (
        None,
        "claude-opus-4-7",
    )
    # Legacy: a bare non-Claude id under a provider key stays on that provider.
    assert decode_subagent_binding("openai-row", "gpt-5") == ("openai-row", "gpt-5")
    assert decode_subagent_binding("openai-row", "prov:row-2:llama") == (
        "row-2",
        "llama",
    )
    assert decode_subagent_binding("openai-row", "prov:broken") is None
    assert decode_subagent_binding("openai-row", "") is None
    assert decode_subagent_binding("", "sonnet") is None


def test_native_roster_admits_cross_provider_composite(mock_db, monkeypatch):
    from app.db import database

    database.create_profile(
        "caller",
        "Caller",
        None,
        {"model": "opus", "enabled_agents": ["cross", "native-helper"]},
    )
    database.create_profile(
        "cross",
        "Cross",
        None,
        {"provider_models": {NATIVE_PROVIDER_KEY: "prov:row-1:gpt-5"}},
    )
    database.create_profile(
        "native-helper",
        "Native Helper",
        None,
        {"provider_models": {NATIVE_PROVIDER_KEY: "sonnet"}},
    )
    monkeypatch.setattr(
        database,
        "get_model_provider",
        lambda *args, **kwargs: {"id": "row-1", "enabled": True},
    )
    monkeypatch.setattr(
        "app.core.provider_agent.validate_provider_model",
        lambda *a, **kw: SimpleNamespace(ok=True),
    )

    roster = available_subagents("caller", None)
    by_id = {t.id: t for t in roster}
    assert set(by_id) == {"cross", "native-helper"}
    assert by_id["cross"].model == "gpt-5"
    assert by_id["cross"].provider_id == "row-1"
    assert by_id["cross"].provider_pinned is True
    assert by_id["native-helper"].model == "sonnet"
    assert by_id["native-helper"].provider_pinned is False
    assert by_id["native-helper"].provider_id is None


def test_provider_roster_pins_native_alias_and_other_provider(mock_db, monkeypatch):
    from app.db import database

    database.create_profile("caller", "Caller", None, {"model": "sonnet"})
    database.create_profile(
        "claude-on-openai",
        "Claude On OpenAI",
        None,
        {"provider_models": {"provider-1": "sonnet"}},
    )
    database.create_profile(
        "other-leg",
        "Other Leg",
        None,
        {"provider_models": {"provider-1": "prov:row-2:llama"}},
    )
    database.create_profile(
        "legacy-same",
        "Legacy Same",
        None,
        {"provider_models": {"provider-1": "gpt-5"}},
    )

    def get_provider(provider_id, *args, **kwargs):
        return {"id": provider_id, "enabled": True}

    monkeypatch.setattr(database, "get_model_provider", get_provider)
    monkeypatch.setattr(
        "app.core.provider_agent.validate_provider_model",
        lambda *a, **kw: SimpleNamespace(ok=True),
    )

    roster = available_subagents("caller", "provider-1")
    by_id = {t.id: t for t in roster if t.model_source == "pin"}
    assert set(by_id) == {"claude-on-openai", "other-leg", "legacy-same"}
    assert by_id["claude-on-openai"].model == "sonnet"
    assert by_id["claude-on-openai"].provider_id is None
    assert by_id["claude-on-openai"].provider_pinned is True
    assert by_id["other-leg"].model == "llama"
    assert by_id["other-leg"].provider_id == "row-2"
    assert by_id["other-leg"].provider_pinned is True
    assert by_id["legacy-same"].model == "gpt-5"
    assert by_id["legacy-same"].provider_pinned is False
    assert by_id["legacy-same"].provider_id is None


def test_disabled_target_provider_drops_only_that_agent(mock_db, monkeypatch):
    from app.db import database

    database.create_profile(
        "caller",
        "Caller",
        None,
        {"model": "opus", "enabled_agents": ["good", "bad"]},
    )
    database.create_profile(
        "good",
        "Good",
        None,
        {"provider_models": {NATIVE_PROVIDER_KEY: "sonnet"}},
    )
    database.create_profile(
        "bad",
        "Bad",
        None,
        {"provider_models": {NATIVE_PROVIDER_KEY: "prov:row-off:m"}},
    )

    def get_provider(provider_id, *args, **kwargs):
        return {"id": provider_id, "enabled": provider_id != "row-off"}

    monkeypatch.setattr(database, "get_model_provider", get_provider)
    monkeypatch.setattr(
        "app.core.provider_agent.validate_provider_model",
        lambda *a, **kw: SimpleNamespace(ok=True),
    )

    roster = available_subagents("caller", None)
    assert [t.id for t in roster] == ["good"]


# ---------------------------------------------------------------------------
# Round-6 audit: the anti-polling doctrine sat inside the Task block, so a
# session with Task disabled read it as advice about a tool it did not have —
# and spent 26.7 of 45 minutes in blocking Bash sleep-polls.
# ---------------------------------------------------------------------------


def test_a_stored_version_runs_only_on_a_subscription_for_db_and_file_agents(mock_db, monkeypatch):
    """Review S7: the replicated default ``{"model": "opus", "version": ...}``
    runs the version on a subscription and the short name in API-key and cloud
    modes, for a database agent (roster target) and a file agent alike."""
    import json

    from app.core import claude_auth_mode, subagent_default
    from app.core.task_dispatch import _task_baseline_model
    from app.db import database

    database.create_profile("caller", "Caller", None, {"model": "opus", "enabled_agents": ["unpinned"]})
    database.create_profile("unpinned", "Unpinned", None, {})
    stored = {subagent_default.SETTING_KEY: json.dumps({"model": "opus", "version": "claude-opus-4-6"})}
    monkeypatch.setattr(database, "get_system_setting", lambda k: stored.get(k))
    monkeypatch.setattr(database, "set_system_setting", lambda k, v: stored.update({k: v}))
    monkeypatch.setattr(subagent_default, "reset_asked", lambda: None)
    mode = {"now": claude_auth_mode.MODE_SUBSCRIPTION}
    monkeypatch.setattr(claude_auth_mode, "current_mode", lambda: mode["now"])

    def runs():
        (target,) = available_subagents("caller", None)
        assert target.model_source == "default"
        db_agent = _task_baseline_model(target, None, None, {}, "caller")
        file_agent = _task_baseline_model(None, None, None, {}, "caller")
        return target.model, db_agent, file_agent, subagent_default.payload()["model"]

    # Subscription -> cloud -> subscription on one worker.
    for now, want in ((claude_auth_mode.MODE_SUBSCRIPTION, "claude-opus-4-6"),
                      (claude_auth_mode.MODE_CLOUD, "opus"),
                      (claude_auth_mode.MODE_SUBSCRIPTION, "claude-opus-4-6")):
        mode["now"] = now
        assert runs() == (want,) * 4, now
    # The owner picks sonnet on a cloud worker: the version is gone everywhere.
    mode["now"] = claude_auth_mode.MODE_CLOUD
    subagent_default.write("sonnet")
    assert json.loads(stored[subagent_default.SETTING_KEY]) == {"model": "sonnet"}
    mode["now"] = claude_auth_mode.MODE_SUBSCRIPTION
    assert runs() == ("sonnet",) * 4

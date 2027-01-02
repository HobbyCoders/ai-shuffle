"""Shared CLI plumbing: store location, engine construction, session listing.

The one job worth calling out is :func:`make_engine`: it compiles the CLI's
system prompt (:func:`resolved_prompt` — the shipped base prompt, the
instruction stack, the skills/agents indexes, the environment block, then any
per-run text) and hands off to :func:`fluid.config.build_engine`. Every CLI
subcommand goes through here so the prompt is assembled in exactly one place.
It also attaches a :class:`~fluid.cli.host.CliHost` so the ``Task`` and
``Monitor`` builtins have a dispatcher; the host rides along as
``engine.ctx.extra["cli_host"]``.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from fluid.config.loader import build_engine
from fluid.config.model import HarnessConfig


def default_store_dir() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "fluid" / "sessions"


def make_store(directory: str | os.PathLike[str] | None = None):
    from fluid.store.jsonl import JsonlStore

    return JsonlStore(directory or default_store_dir())


def resolved_prompt(
    config: HarnessConfig,
    *,
    extra_system: str | None = None,
    provider_name: str | None = None,
    guidance_home: Path | None = None,
    wired: frozenset[str] | None = None,
    model: str | None = None,
    attended: bool = True,
):
    """CLI prompt assembly, delegated to the shared compiler.

    The CLI is an application in the compiler's sense, so it supplies the
    ``base`` section itself (ruling A12 forbids only a *hidden* base):

    * ``config.system`` set → it IS the base. It replaces the default rather
      than being appended — ``system`` in config.toml is "your own base
      prompt".
    * otherwise ``base_prompt = true`` (the default) → the shipped
      :data:`~fluid.cli.prompt.DEFAULT_BASE_PROMPT`; ``false`` → no base.

    The base comes first, so it is the byte-stable prefix providers cache.
    Environment injection is on: the base prompt and the tool descriptions
    both point the model at the environment block for shell syntax, cwd, and
    date. Under code mode the code-mode addendum is static text and joins the
    base ahead of the dated environment block, so the daily date change never
    invalidates it; ``extra_system`` (per-run text) rides as an
    ``extra_blocks`` entry after everything else. Native agent definitions
    are always included when instruction discovery is enabled.
    ``provider_name`` picks the engine leg the prompt is for: the delegated
    ``claude`` provider gets a prompt without the native-only tools and
    without the code-mode addendum, since that engine serves neither.
    ``wired`` names the host capabilities the session will carry (see
    :data:`~fluid.cli.prompt.TOOL_CAPABILITIES`); prose about a tool whose
    capability is absent is left out, as the tool's schema is.
    ``attended=False`` says no human can answer AskUser (see
    :func:`make_engine`).

    The compiler places the environment block after the instruction stack and
    the skills/agents indexes, so the daily date change invalidates only the
    cached suffix from that point on, never the base prompt in front of it.

    Returns the :class:`~fluid.context.compiler.CompiledPrompt` (text + labeled
    sections); :func:`resolved_system` is its ``.text``.
    """
    import dataclasses

    from fluid.cli.prompt import code_mode_addendum, default_base_prompt
    from fluid.codemode.skills import DEFAULT_SKILLS_ROOT
    from fluid.context.compiler import PromptInputs, compile_prompt

    enabled = config.instruction_files.enabled
    inputs = PromptInputs(
        base=None,
        extra_blocks=[extra_system] if extra_system else [],
        cwd=config.cwd,
        include_env=True,
        include_global_instructions=enabled and config.instruction_files.discover_global,
        include_project_instructions=enabled and config.instruction_files.discover_project,
        include_skills=enabled and config.instruction_files.discover_skills,
        include_agents=enabled,
        include_plugins=enabled and config.instruction_files.discover_plugins,
        memories_dir=(
            (config.skills_dir or str(DEFAULT_SKILLS_ROOT))
            if config.continual
            else None
        ),
        setting_sources=config.setting_sources,
        # ``model`` (a /model switch) else the run's: picks the
        # behaviour rules for that model's family.
        model=model or _session_model(config, provider_name),
    )
    if config.system:
        base: str | None = config.system
    elif config.base_prompt:
        # An unattended run's base prompt depends on whether the compiled
        # prompt lists agent types (unattended_deferrals); ask the compiler
        # itself rather than repeating its discovery rules.
        agent_types = not attended and lists_agent_types(
            compile_prompt(dataclasses.replace(inputs, include_env=False))
        )
        base = default_base_prompt(
            config, provider_name=provider_name, guidance_home=guidance_home,
            wired=wired, attended=attended, agent_types=agent_types,
        )
    else:
        base = None
    addendum = code_mode_addendum(config, provider_name=provider_name, wired=wired)
    if addendum:
        base = "\n\n".join(b for b in (base, addendum) if b)
    return compile_prompt(dataclasses.replace(inputs, base=base))


def lists_agent_types(compiled: Any) -> bool:
    """Whether a compiled prompt carries the agent-types index Task delegates from."""
    return any(section.kind == "agents" for section in compiled.sections)


def refresh_rules_for_model(engine: Any, previous: str | None, model: str) -> bool:
    """After a /model switch to another model family, recompile the native
    engine's system prompt so it carries that family's behaviour rules (the
    learned rules are rendered per family). Same family, the delegated leg
    (its CLI was spawned with its prompt), or an engine not built by
    :func:`make_engine`: nothing changes. True when the prompt was rebuilt."""
    from fluid.codemode.behavior import family_for

    recompile = getattr(engine, "_cli_recompile", None)
    if recompile is None or family_for(previous) == family_for(model):
        return False
    compiled = recompile(model)
    engine.system, engine.system_sections = compiled.text, compiled
    return True


def _session_model(config: HarnessConfig, provider_name: str | None) -> str:
    """The model this run uses, as the base prompt resolves it."""
    try:
        return config.model_for(provider_name)
    except KeyError:
        return config.default_model


def resolved_system(
    config: HarnessConfig,
    *,
    extra_system: str | None = None,
    provider_name: str | None = None,
) -> str | None:
    """The compiled CLI system prompt as a plain string."""
    return resolved_prompt(
        config, extra_system=extra_system, provider_name=provider_name
    ).text


def code_mode_unavailable(config: HarnessConfig, provider_name: str | None) -> str | None:
    """Why this run cannot honour ``code_mode``, or None when it can.

    ``--continual`` switches code mode on, and a config file may set it, but
    the delegated ``claude`` engine has no ``run_python``: the CLI owns the
    tool loop. The engine ignores the flag; this is the message that tells the
    user so instead of leaving them to wonder why cells never run.
    """
    from fluid.cli.prompt import is_delegated_provider

    if not config.code_mode or not is_delegated_provider(config, provider_name):
        return None
    return (
        "code mode is not available on the claude provider (the CLI runs its "
        "own tool loop); continuing without it"
    )


def make_engine(
    config: HarnessConfig,
    store,
    *,
    provider_name: str | None = None,
    provider: Any | None = None,
    bus=None,
    session_id: str | None = None,
    extra_system: str | None = None,
    registry: Any | None = None,
    claude_cmd: list[str] | None = None,
    permission_responder: Any | None = None,
    background_host: bool = True,
    attended: bool = True,
):
    """Construct the engine for a CLI run with the instruction stack injected.

    ``permission_responder`` answers permission prompts raised by child
    subagents (the REPL passes its own y/N prompt; one-shot runs deny).
    ``background_host=False`` skips the host, leaving Task/Monitor unavailable.
    ``attended=False`` is a session no human can answer (a one-shot run off a
    terminal): AskUser is answered at once with "nobody is attached", and
    neither its description nor the prompt promises that answers arrive.
    """
    unavailable = code_mode_unavailable(config, provider_name)
    if unavailable:
        print(f"fluid: {unavailable}", file=sys.stderr)
    wired = wired_capabilities(
        config, store, provider_name=provider_name, background_host=background_host,
    )
    compiled = resolved_prompt(
        config, extra_system=extra_system, provider_name=provider_name, wired=wired,
        attended=attended,
    )
    engine = build_engine(
        config,
        store,
        provider_name=provider_name,
        provider=provider,
        bus=bus,
        session_id=session_id,
        system=compiled.text,
        system_sections=compiled,
        registry=registry,
        claude_cmd=claude_cmd,
    )
    from fluid.cli.prompt import is_delegated_provider

    if not is_delegated_provider(config, provider_name):
        # /model may switch families mid-session (refresh_rules_for_model).
        engine._cli_recompile = lambda model: resolved_prompt(
            config, extra_system=extra_system, provider_name=provider_name,
            wired=wired, model=model, attended=attended,
        )
    if not attended:
        mark_unattended(engine)
    if background_host:
        from fluid.cli.host import CliHost

        CliHost(
            config, store, provider=provider, provider_name=provider_name,
            permission_responder=permission_responder,
        ).attach(engine)
    from fluid.cli.prompt import session_builtin_tools, unattended_deferrals

    defer_unattended_tools(engine, unattended_deferrals(
        session_builtin_tools(config, provider_name=provider_name, wired=wired),
        attended=attended,
        agent_types=lists_agent_types(compiled),
    ))
    return engine


def defer_unattended_tools(engine: Any, names: frozenset[str]) -> None:
    """Start an unattended run's person- and session-facing tools deferred.

    ``names`` (:func:`~fluid.cli.prompt.unattended_deferrals`, the decision
    the prompt was composed from) stay registered and callable: the
    deferred-tool catalog names them and ToolSearch loads one on demand. Done
    once at session build, after the host registered its tools and before the
    first request, so the tool list is stable from the start.
    """
    registry = getattr(engine, "registry", None)
    if registry is None:
        return
    for name in sorted(names):
        registry.defer_schema(name)
    task = registry.get("Task")
    if task is not None and "Monitor" in names:
        from fluid.tools.builtins.task import MONITOR_BULLET

        registry.amend_spec("Task", description=task.description.replace(MONITOR_BULLET, ""))


def mark_unattended(engine: Any) -> None:
    """Answer ``engine``'s AskUser at once: no human can (see make_engine).

    Posting would tell the model an answer will arrive, and nobody is there
    to give one. The host's existing ``auto_answer_questions`` hook answers in
    the same turn instead (native AskUser and the delegated CLI's question
    tool), so no question is left pending, and AskUser's description stops
    promising answers. Subagents of this engine inherit it (CliHost).
    """
    from fluid.engine.delegated import DelegatedLoop
    from fluid.tools.builtins import ask_user, bash, monitor
    from fluid.tools.fragments import ONE_SHOT_RUN_KEY

    if is_unattended(engine):
        return  # The descriptions below are amended once.
    engine.ctx.extra["auto_answer_questions"] = ask_user.answer_unattended
    engine.ctx.extra[ONE_SHOT_RUN_KEY] = True
    registry = getattr(engine, "registry", None)
    if registry is not None:
        registry.amend_spec("AskUser", description=ask_user.describe(attended=False))
        # Builds and installs run in the foreground (see the prompt's Tools
        # section); Monitor's description says the same, on the same
        # condition: only a session that has Bash has a foreground.
        from fluid.cli.prompt import effective_builtin_tools

        has_bash = "Bash" in effective_builtin_tools(
            getattr(engine, "allowed_tools", None),
            getattr(engine, "disallowed_tools", None) or (),
        )
        spec = registry.get("Bash")
        if spec is not None:
            registry.amend_spec(
                "Bash", description=bash.unattended_description(
                    spec.description, delegated=isinstance(engine, DelegatedLoop)),
            )
        spec = registry.get("Monitor")
        if spec is not None:
            registry.amend_spec("Monitor", description=monitor.unattended_description(
                spec.description, foreground=has_bash))


def is_unattended(engine: Any) -> bool:
    """True when :func:`mark_unattended` applies to ``engine``."""
    from fluid.tools.builtins import ask_user

    ctx = getattr(engine, "ctx", None)
    hook = ctx.extra.get("auto_answer_questions") if ctx is not None else None
    return hook is ask_user.answer_unattended


def wired_capabilities(
    config: HarnessConfig,
    store,
    *,
    provider_name: str | None = None,
    background_host: bool = True,
) -> frozenset[str]:
    """The host capabilities a CLI session's tool context will carry.

    Mirrors what :func:`build_engine` and :class:`~fluid.cli.host.CliHost`
    wire: recall over the store when it can search, the Task, Monitor and
    agent-messaging routes when the host is attached, the learner's store under
    ``continual`` or code mode, and the capabilities the native loop wires
    itself (not on the delegated leg, which cannot serve them).
    """
    from fluid.cli.prompt import NATIVE_WIRED_CAPABILITIES, is_delegated_provider

    wired: set[str] = set()
    if callable(getattr(store, "search", None)):
        wired.add("session_search")
    if callable(getattr(store, "session_slice", None)):
        wired.add("session_view")
    if background_host:
        wired.update({
            "task_dispatch", "swarm", "monitor_spawn", "agent_roster", "agent_message",
        })
    wired.update({"recall_store", "memory_store"})
    if not is_delegated_provider(config, provider_name):
        wired.update(NATIVE_WIRED_CAPABILITIES)
    return frozenset(wired)


def host_of(engine: Any):
    """The :class:`~fluid.cli.host.CliHost` attached to ``engine``, or None."""
    ctx = getattr(engine, "ctx", None)
    return ctx.extra.get("cli_host") if ctx is not None else None


def list_sessions(
    directory: str | os.PathLike[str] | None = None, *, limit: int | None = None
) -> list[dict[str, Any]]:
    """List persisted sessions in a JSONL store directory (newest first).

    Each row carries ``session_id``, ``created_at``, ``last_active`` (the newest
    node or head-move timestamp, or ``created_at`` for an empty session),
    ``nodes``, ``first_message`` (the first user turn's text, untruncated) and
    the ``model``/``provider`` of the most recent turn when the event log
    recorded one.

    Rows rank on ``max(last_active, log mtime)``: a fork or rewind on an old log
    writes a head record with no timestamp, and the mtime still moves it to
    the top. Because that rank is never below the mtime, logs are parsed in
    mtime order and parsing stops as soon as the next log cannot reach the
    ``limit`` already collected — ``--continue`` reads one log, not all of
    them. A line that does not parse is skipped; a log with nothing
    recognisable in it is not a session.
    """
    if limit is not None and limit <= 0:
        return []
    d = Path(directory or default_store_dir())
    if not d.is_dir():
        return []
    candidates: list[tuple[float, Path]] = []
    for log in d.glob("*.jsonl"):
        if log.name.endswith(".events.jsonl"):
            continue
        try:
            candidates.append((log.stat().st_mtime, log))
        except OSError:
            continue
    candidates.sort(key=lambda c: (c[0], c[1].name), reverse=True)
    rows: list[dict[str, Any]] = []
    for mtime, log in candidates:
        if limit is not None and len(rows) >= limit:
            floor = sorted(r["_rank"] for r in rows)[-limit]
            if mtime < floor:
                break
        row = _session_row(log, mtime)
        if row is not None:
            rows.append(row)
    rows.sort(key=lambda r: (r["_rank"], r["last_active"], r["created_at"]), reverse=True)
    if limit is not None:
        rows = rows[:limit]
    for row in rows:
        del row["_rank"]
        row["model"], row["provider"] = _last_turn_model(
            d / f"{row['session_id']}.events.jsonl"
        )
    return rows


def _session_row(log: Path, mtime: float) -> dict[str, Any] | None:
    """One listing row from a session log, or None when nothing in it parses."""
    created_at = 0.0
    last_active = 0.0
    nodes = 0
    first_message: str | None = None
    seen = False
    try:
        with log.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                kind = rec.get("t")
                if kind == "meta":
                    seen = True
                    created_at = float(rec.get("created_at") or 0.0)
                elif kind == "node":
                    seen = True
                    nodes += 1
                    node = rec.get("node") or {}
                    last_active = max(last_active, float(node.get("ts") or 0.0))
                    if first_message is None:
                        first_message = _first_user_text(node.get("message") or {})
                elif kind == "head":
                    seen = True
                    last_active = max(last_active, float(rec.get("ts") or 0.0))
    except (OSError, ValueError, TypeError):
        return None
    if not seen:
        return None
    last_active = last_active or created_at
    return {
        "session_id": log.name[: -len(".jsonl")],
        "created_at": created_at,
        "last_active": last_active,
        "nodes": nodes,
        "first_message": first_message,
        "_rank": max(last_active, mtime),
    }


def _first_user_text(message: dict[str, Any]) -> str | None:
    """Text of a stored user message, or None when it is not a user turn."""
    if message.get("role") != "user":
        return None
    # The engine appends its per-turn reminders (deferred catalog, notes, the
    # environment note) as further text blocks on the same node; they are not
    # the user's words and do not belong in a listing.
    parts = [
        b.get("text", "") for b in message.get("content", [])
        if isinstance(b, dict) and b.get("kind") == "text"
        and not str(b.get("text", "")).lstrip().startswith("<system-reminder>")
    ]
    text = " ".join(p for p in parts if p).strip()
    return text or None


def _last_turn_model(events_path: Path) -> tuple[str | None, str | None]:
    """(model, provider) from the newest ``TurnStarted`` event, if any."""
    if not events_path.exists():
        return None, None
    model = provider = None
    try:
        with events_path.open(encoding="utf-8") as fh:
            for line in fh:
                if '"TurnStarted"' not in line:
                    continue
                rec = json.loads(line)
                if rec.get("_cls") == "TurnStarted":
                    model = rec.get("model") or model
                    provider = rec.get("provider") or provider
    except (OSError, json.JSONDecodeError):
        pass
    return model, provider


def latest_session_id(directory: str | os.PathLike[str] | None = None) -> str | None:
    """The most recently active session in the store, for ``--continue``."""
    rows = list_sessions(directory, limit=1)
    return rows[0]["session_id"] if rows else None


def _snippet(text: str | None, width: int) -> str:
    if not text:
        return "-"
    flat = " ".join(text.split())
    return flat if len(flat) <= width else flat[: width - 1] + "…"


def _stamp(ts: float) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def format_sessions(rows: list[dict[str, Any]], *, snippet_width: int = 48) -> str:
    """Render :func:`list_sessions` rows as an aligned table (newest first).

    Columns: id, created, last active, node count, model (``provider/model``
    when both are known), first user message truncated to ``snippet_width``.
    """
    if not rows:
        return "(no sessions)"
    header = ("SESSION", "CREATED", "LAST ACTIVE", "NODES", "MODEL", "FIRST MESSAGE")
    table = [header]
    for r in rows:
        model = r.get("model") or "-"
        if r.get("provider") and r.get("model"):
            model = f"{r['provider']}/{r['model']}"
        table.append((
            str(r["session_id"]),
            _stamp(r.get("created_at", 0.0)),
            _stamp(r.get("last_active", 0.0)),
            str(r.get("nodes", 0)),
            model,
            _snippet(r.get("first_message"), snippet_width),
        ))
    widths = [max(len(row[i]) for row in table) for i in range(len(header) - 1)]
    lines = []
    for row in table:
        cells = [row[i].ljust(widths[i]) for i in range(len(widths))] + [row[-1]]
        lines.append("  ".join(cells).rstrip())
    return "\n".join(lines)

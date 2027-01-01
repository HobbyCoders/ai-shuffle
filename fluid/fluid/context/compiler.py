"""Dynamic system-prompt compiler — fluid owns prompt assembly (ruling A1/A12).

The harness, not the embedding application, compiles the final system prompt —
the same relationship Claude Code has to its own prompt. The application passes
only what it alone knows:

* ``base``          — the agent's *configured* system prompt, verbatim. There is
                      no hidden curated base underneath it (ruling A12): an
                      empty/None base means the agent runs with just the
                      compiled context around it.
* ``extra_blocks``  — app-private text blocks appended after the base (security
                      instructions, per-agent memory, request-time appends…).

Everything else the compiler gathers itself:

* environment block — cwd, platform, OS, shell, repo-or-not, project
                      manifests (``fluid.context.environment``); the date and
                      git state ride each turn as a reminder instead
* instruction stack — Fluid-native AGENTS.md discovery
                      (``fluid.context.instructions.build_instruction_blocks``);
* skills index      — name+description only; bodies load on demand via the
                      ``Skill`` builtin (progressive disclosure). Omitted when
                      ``PromptInputs.tools`` says the session has no ``Skill``;
* agents index      — the native ``.agents/agents`` catalog, again
                      name+description only; the definitions themselves reach a
                      host dispatcher via ``ctx.extra["agent_registry"]``.
                      Omitted when ``PromptInputs.tools`` says the session has
                      no ``Task``.

Layering order (stable — prompt-cache friendly):
    base → instruction stack → skills index → agents index → learned-memory
    snapshot → environment → extra blocks

Two views of the same compilation:

* :func:`compile_prompt` — a :class:`CompiledPrompt` that keeps the joined text
  *plus* the labeled sections it was built from (one per instruction file, with
  its path); hosts send ``.text``;
* :func:`compile_system_prompt` — just the joined string, exactly
  ``compile_prompt(...).text``, so the two can never drift.

The sections exist for the context-usage breakdown (``loop.get_context_usage()``):
pricing "memory files" separately from "system prompt" needs attribution the
joined string has already lost.

A host that only *appends* to a vendor agent's own prompt (one that gathers
env/instructions itself) must NOT use this compiler for those parts; compiling
both would duplicate (ruling A3). AI Shuffle's claude CLI leg replaces the
CLI's prompt, so it sends this compiler's output as the whole prompt.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass, field

from fluid.context.agents import discover_agents
from fluid.context.environment import environment_block
from fluid.context.instructions import build_instruction_blocks, discover_skills

SKILLS_HEADER = (
    "# Available skills\n"
    "Load a skill's full instructions with the Skill tool before doing a task "
    "it covers."
)

# Rendered under the skills header only when the index lists a plugin skill
# (issue #2003). Plugin skills are third-party: their descriptions are written
# to match broadly, and a model told to load a skill "before doing a task it
# covers" loaded a prose-editing plugin for a coding brief because one step
# wrote a README. Plugin skills are therefore opt-in; user, project and
# built-in skills keep the header's rule. The ``<plugin>:<name>`` namespace is
# the marker, so no entry pays extra tokens and catalogs without plugin skills
# are unchanged. Shared by both legs (the app reuses it for the delegated
# leg's list).
PLUGIN_SKILLS_NOTE = (
    "Skills named <plugin>:<name> are opt-in: use one only when the user asks "
    "for it or the task is mainly its job, not because one step (a README, a "
    "commit message) touches its topic."
)

AGENTS_HEADER = (
    "# Available agent types\n"
    "These agent types can be delegated to with the Task tool. Each runs in "
    "its own session with its own system prompt and tools and reports back — "
    "pick the one whose description matches the work."
)


@dataclass(kw_only=True)
class PromptInputs:
    """Inputs to :func:`compile_prompt`. App-supplied fields first."""

    base: str | None = None
    extra_blocks: Sequence[str] = field(default_factory=tuple)
    cwd: str | os.PathLike[str] = "."
    include_env: bool = True
    # Host-supplied text naming the machine this session runs on (the app's
    # ``Worker:`` line). Rendered inside the environment section's stable
    # half; ``None`` omits it. Ignored when ``include_env`` is off.
    worker: str | None = None
    include_global_instructions: bool = True
    include_project_instructions: bool = True
    include_skills: bool = True
    # Native ``.agents/agents`` catalog advertised for Task delegation.
    include_agents: bool = True
    # Continual-learner memory (fluid.codemode.skills): the facts the
    # synthesizer distilled from past sessions' journals, rendered as a frozen
    # snapshot after the indexes and before the environment block — the most
    # cross-session-mutable section sits nearest the volatile tail. The value
    # is the skills root (the continual store's home); ``None`` omits the
    # section (continual learning off).
    memories_dir: str | os.PathLike[str] | None = None
    # The session's model: picks which family-specific behaviour rules the
    # memory section renders (fluid.codemode.behavior). ``None`` renders
    # only the rules for every model.
    model: str | None = None
    # Enabled plugins (~/.fluid/plugins, gated by the settings stack's
    # enabledPlugins map) contribute their skills and agents to the indexes,
    # namespaced <plugin>:<name> and just as deferred — descriptions only.
    include_plugins: bool = True
    # Which filesystem scopes discovery may draw from — the Agent SDK's
    # ``setting_sources`` vocabulary: any subset of ("user", "project",
    # "local"). ``None`` means no restriction. "user" gates the ~/.fluid
    # tree (global instructions/skills/agents and plugins), "project" the
    # git-root→cwd walk. The ``include_*`` flags still apply on top — a
    # source restriction only ever removes.
    setting_sources: tuple[str, ...] | None = None
    # The session's tool surface, when the host restricts it (ruling T9).
    # ``None`` means "no filter — describe everything". When a set is supplied,
    # a section whose subject tool the session cannot call is omitted: the
    # skills index needs ``Skill``, the agents index needs ``Task``. The
    # ``include_*`` flags still apply on top — this only ever removes.
    tools: frozenset[str] | None = None
    # Whether the environment section names Fluid's shell. A host whose agent
    # runs its own shell tool (AI Shuffle's claude CLI path) turns it off.
    describe_shell: bool = True


# Section kinds a compiled prompt can carry. ``memory`` sections additionally
# carry the instruction file's ``path`` and ``scope``; a ``tools`` section is
# host-contributed tool documentation priced under the tool categories by the
# usage breakdown (see :mod:`fluid.context.usage`).
SECTION_KINDS = ("base", "memory", "skills", "agents", "environment", "extra",
                 "tools")
@dataclass(frozen=True, kw_only=True)
class PromptSection:
    """One labeled slice of the compiled system prompt."""

    kind: str  # one of SECTION_KINDS
    text: str
    path: str | None = None  # memory sections: the instruction file it came from
    scope: str | None = None  # memory sections: "global" | "project" | "nested"
    # tools sections: the full registry tool name this block documents. Absent
    # (None) on any other kind; a tools section without one prices as system
    # prompt rather than being misattributed.
    tool_name: str | None = None


@dataclass(frozen=True, kw_only=True)
class CompiledPrompt:
    """The compiled prompt in both views: joined text + its labeled sections."""

    sections: tuple[PromptSection, ...] = ()
    text: str | None = None
    # ``(section, reason)`` for each gathering step that failed and was left
    # out; the other sections still compiled. Bounded (see :func:`degrade`).
    degraded: tuple[tuple[str, str], ...] = ()

    def of_kind(self, *kinds: str) -> tuple[PromptSection, ...]:
        return tuple(s for s in self.sections if s.kind in kinds)


# A degraded reason is one line for a log and a status, not a traceback.
DEGRADED_REASON_CHARS = 160
DEGRADED_MAX = 8


def degrade(degraded: list[tuple[str, str]], section: str, exc: BaseException) -> None:
    """Record that ``section`` was left out because of ``exc``, bounded.

    The caller logs the list once per compilation; a failing gathering step
    costs its own section, never the whole prompt.
    """
    if len(degraded) >= DEGRADED_MAX:
        return
    reason = " ".join(f"{type(exc).__name__}: {exc}".split())
    if len(reason) > DEGRADED_REASON_CHARS:
        reason = reason[: DEGRADED_REASON_CHARS - 1] + "…"
    degraded.append((section, reason))


def _fallback_environment(cwd: str | os.PathLike[str], worker: str | None) -> str:
    """The environment section when gathering it failed: the working
    directory, the relative-time rule (no other section carries it) and the
    host's worker lines."""
    from fluid.context.time_awareness import RELATIVE_TIME_RULE

    lines = ["# Environment", f"Working directory: {cwd}", RELATIVE_TIME_RULE]
    if worker and worker.strip():
        lines.append(worker.strip())
    return "\n".join(lines)


def _tool_available(tools: frozenset[str] | None, name: str) -> bool:
    """Can this session call ``name``? ``None`` (no filter) means yes."""
    return tools is None or name in tools


def skills_index(
    cwd: str | os.PathLike[str],
    *,
    include_global: bool = True,
    include_project: bool = True,
    include_plugins: bool = False,
    plugins: list | None = None,
) -> str | None:
    """Progressive-disclosure skills listing (name + description only).

    Sorted by name: the index feeds the cached prompt prefix, so its order must
    not depend on filesystem walk order. A skill whose frontmatter sets
    ``disable-model-invocation: true`` is left out (the Skill tool still loads
    it by name), and :data:`PLUGIN_SKILLS_NOTE` follows the header whenever a
    plugin skill is listed.
    """
    skills = [
        s for s in discover_skills(
            cwd,
            include_global=include_global,
            include_project=include_project,
            include_plugins=include_plugins,
            plugins=plugins,
        )
        if s.model_invocable
    ]
    if not skills:
        return None
    lines = "\n".join(
        f"- {s.name}: {skill_summary(s.description)}"
        for s in sorted(skills, key=lambda s: s.name)
    )
    return f"{skills_header(SKILLS_HEADER, skills)}\n{lines}"


# A skills index is an index: the name and enough of the description to pick
# the skill. The full SKILL.md, frontmatter included, loads on demand. Long
# descriptions (trigger-phrase lists, 500+ chars) cost every request.
SKILL_SUMMARY_CHARS = 200


def skill_summary(description: str, cap: int = SKILL_SUMMARY_CHARS) -> str:
    """``description`` on one line, cut at a word boundary near ``cap``."""
    text = " ".join((description or "").split())
    if len(text) <= cap:
        return text
    cut = text.rfind(" ", 0, cap)
    if cut < cap // 2:
        cut = cap - 1
    return text[:cut].rstrip(" ,;:") + "…"


def skills_header(header: str, skills: Sequence) -> str:
    """``header``, plus :data:`PLUGIN_SKILLS_NOTE` when ``skills`` lists a
    plugin skill — the one place both legs decide the note."""
    if any(getattr(s, "scope", "") == "plugin" for s in skills):
        return f"{header}\n{PLUGIN_SKILLS_NOTE}"
    return header


def agents_index(
    cwd: str | os.PathLike[str],
    *,
    include_global: bool = True,
    include_project: bool = True,
    include_plugins: bool = False,
    plugins: list | None = None,
) -> str | None:
    """Delegation catalog: the discovered agent types (name + description).

    Same shape and the same name sort as :func:`skills_index` (CE7) — one line
    per agent, bodies left out. The bodies are system prompts for the *worker*
    session; the caller only needs to know what exists to delegate to. The
    definitions themselves reach a host dispatcher through
    ``ctx.extra["agent_registry"]``, not through this text.
    """
    agents = discover_agents(
        cwd,
        include_global=include_global,
        include_project=include_project,
        include_plugins=include_plugins,
        plugins=plugins,
    )
    if not agents:
        return None
    lines = "\n".join(
        f"- {a.name}: {a.description}" for a in sorted(agents, key=lambda a: a.name)
    )
    return f"{AGENTS_HEADER}\n{lines}"


def compile_prompt(inputs: PromptInputs) -> CompiledPrompt:
    """Assemble the system prompt, keeping the sections it was built from.

    The instruction stack contributes ONE section per instruction file (in the
    stack's own order), so per-file attribution survives; every other input is a
    single section. ``text`` is the sections joined with blank lines.

    Each gathering step runs inside its own guard: one that raises (an
    unreadable instruction file, a malformed skill or plugin, an odd project
    manifest) is left out and recorded in ``degraded``, and every other
    section still compiles. A failed environment section falls back to the
    working directory and the relative-time rule.
    """
    sections: list[PromptSection] = []
    degraded: list[tuple[str, str]] = []
    # Source gating (setting_sources): "user" turns the ~/.fluid tree and
    # plugins on or off, "project" the git-root→cwd walk. None = no restriction.
    sources = inputs.setting_sources
    user_on = sources is None or "user" in sources
    project_on = sources is None or "project" in sources
    include_global = inputs.include_global_instructions and user_on
    include_project = inputs.include_project_instructions and project_on

    want_skills = inputs.include_skills and _tool_available(inputs.tools, "Skill")
    want_agents = inputs.include_agents and _tool_available(inputs.tools, "Task")
    plugins: list | None = None
    if inputs.include_plugins and user_on and (want_skills or want_agents):
        try:
            from fluid.context.plugins import discover_plugins

            plugins = discover_plugins(
                inputs.cwd,
                sources=sources if sources is not None else ("user", "project", "local"),
            )
        except Exception as exc:  # noqa: BLE001 — the indexes compile without plugins
            degrade(degraded, "plugins", exc)

    if inputs.base and inputs.base.strip():
        sections.append(PromptSection(kind="base", text=inputs.base.rstrip()))
    if include_global or include_project:
        try:
            sections.extend(
                PromptSection(kind="memory", text=block, path=file.path, scope=file.scope)
                for file, block in build_instruction_blocks(
                    inputs.cwd,
                    include_global=include_global,
                    include_project=include_project,
                )
                if block.strip()
            )
        except Exception as exc:  # noqa: BLE001
            degrade(degraded, "instructions", exc)
    for kind, wanted, build in (
        ("skills", want_skills, skills_index), ("agents", want_agents, agents_index),
    ):
        if not wanted:
            continue
        try:
            index = build(
                inputs.cwd,
                include_global=include_global,
                include_project=project_on,
                include_plugins=plugins is not None,
                plugins=plugins,
            )
        except Exception as exc:  # noqa: BLE001
            degrade(degraded, kind, exc)
            continue
        if index:
            sections.append(PromptSection(kind=kind, text=index))
    if inputs.memories_dir is not None:
        try:
            from fluid.codemode.skills import SkillStore, project_key_for

            store = SkillStore(inputs.memories_dir)
            # Project-scoped entries render only into their own project's
            # sessions; global entries render everywhere.
            section = store.render_memory_section(
                project_key_for(inputs.cwd), model=inputs.model
            )
            if section:
                sections.append(
                    PromptSection(
                        kind="memory",
                        text=section,
                        path=str(store.memories_path),
                        scope="global",
                    )
                )
            from fluid.codemode.standing import place, render_section

            allowed = render_section(store._facts, place(store._facts, project_key_for(inputs.cwd), inputs.cwd))
            if allowed:
                sections.append(PromptSection(kind="extra", text=allowed))
        except Exception as exc:  # noqa: BLE001
            degrade(degraded, "learned memory", exc)
    if inputs.include_env:
        # The fixed half only. The date and the git state ride each turn as a
        # system-reminder instead (``NativeLoop._environment_reminder``), so a
        # new day or a commit no longer rewrites the cached prompt prefix.
        try:
            env = environment_block(
                inputs.cwd, include_volatile=False, worker=inputs.worker,
                shell=inputs.describe_shell,
            )
        except Exception as exc:  # noqa: BLE001
            degrade(degraded, "environment", exc)
            env = _fallback_environment(inputs.cwd, inputs.worker)
        sections.append(PromptSection(kind="environment", text=env))
    for block in inputs.extra_blocks:
        if block and block.strip():
            sections.append(PromptSection(kind="extra", text=block.rstrip()))
    text = "\n\n".join(s.text for s in sections) if sections else None
    return CompiledPrompt(sections=tuple(sections), text=text, degraded=tuple(degraded))


def compile_system_prompt(inputs: PromptInputs) -> str | None:
    """Assemble the final system prompt. Returns ``None`` only when every
    section is disabled/empty (so callers can distinguish "no prompt at all")."""
    return compile_prompt(inputs).text

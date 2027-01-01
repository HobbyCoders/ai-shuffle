"""CodeModeSession — the code-mode orchestrator wired into ``NativeLoop``.

Owns the persistent kernel for a session, projects the registry's work-tools
into the kernel VFS, and implements the four code-mode tools:

- ``run_python``    — execute code in the persistent kernel (engine-driven);
- ``list_tools``    — names + one-line summaries of callable tools;
- ``search_tools``  — keyword search over the same catalog;
- ``read_tool_docs``— the generated typed stub (signature + docstring) for a tool.

When the host restricts the session's tool surface it sets ``tool_filter``
(ruling T9); every one of those four tools, the projected VFS, and the host-call
gate then behave as though a filtered tool does not exist.

With a :class:`~fluid.codemode.skills.SkillStore` attached, the session is also
the driver of the *continual harness*: persistent skills mount into the kernel
as ``skills.<name>``, ``save_skill``/``delete_skill`` are projected as gated
in-kernel tools, every executed cell is journaled, and (when a synthesizer is
wired) new journal entries trigger a background distillation pass that turns
recurring workflows into new skills.

When code-mode is active the model's *schema* is only these four tools; the
underlying tools stay in the registry (dispatched via host calls) and in the
projection (discoverable), carrying zero prompt-schema cost.

Each in-kernel tool call is gated by ``HostBridge`` — the same PreToolUse hook →
PermissionEngine (incl. doom-loop) → dispatch → PostToolUse pipeline the JSON
path uses, with the ``code_mode_allowed=False`` escape hatch enforced host-side.
The session wraps that bridge with the engine's two round-trips back to the
human — ``PermissionRequest`` (``on_permission``) and the input-required/MRTR
``QuestionRequest`` (``on_input_required``, which is what lets an in-kernel
``AskUser`` actually reaches the user) — and emits
``ToolUse``/``ToolResult`` events so in-kernel calls are as observable as JSON
calls.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Callable
from typing import Any

from fluid.audio import CLIPS_DROPPED, RECORDINGS_DROPPED, fit_audio
from fluid.codemode.bridge import HostBridge
from fluid.codemode.journal import (
    FrictionDetector, LearnerDrain, append_friction, conversation_entry, notify_learner,
)
from fluid.codemode.kernel import HostReply, current_host_call_salvage
from fluid.codemode.projection import Projection, func_name
from fluid.codemode.skills import SkillStore, referenced_skills, validate_skill
from fluid.codemode.subprocess_kernel import KernelConfig, SubprocessKernel
from fluid.codemode.truncate import FULL_STDOUT_MAX
from fluid.codemode.verify import verify_sources, verify_store
from fluid.context.screening import clip_redacted, redact_text
from fluid.context.steering import STEER_CUT_TEXT, STEER_SKIP_TEXT
from fluid.events.model import HookEvent, ToolResult, ToolUse
from fluid.permissions.engine import PermissionEngine
from fluid.store.base import new_id
from fluid.tools import spill
from fluid.tools.fragments import CODE_MODE_ERROR_RULE, DEPENDENCY_AWARE_BATCHING
from fluid.tools.hardening import fence_shell_output
from fluid.tools.registry import ToolAudio, ToolCtx, ToolOutcome, ToolRegistry, ToolSpec

CODE_MODE_SOURCE = "codemode"
SKILLS_SOURCE = "skills"
# A saved skill's description in list_tools/search_tools: its docstring's
# first line, which nothing else bounds. read_tool_docs shows the whole source.
SKILL_DESCRIPTION_CHARS = 160


def _brief(description: str) -> str:
    if len(description) <= SKILL_DESCRIPTION_CHARS:
        return description
    return description[:SKILL_DESCRIPTION_CHARS - 1].rstrip() + "…"


def _mount_key(files: dict[str, str]) -> tuple:
    """Change-detection key for one kernel VFS mount: each file's name and
    the digest of the exact text mounted."""
    return tuple(sorted(
        (name, hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest())
        for name, text in files.items()
    ))

_RUN_PYTHON_DESC = (
    "Execute Python in a persistent per-session kernel: names you bind stay "
    "bound from one cell to the next. Persistence is not a guarantee across "
    "TURNS — the kernel can be recycled while a turn is parked, and when that "
    "happens the next cell's result opens with a note saying so; a NameError "
    "for a tool you imported earlier means exactly that, so re-import and "
    "carry on rather than treating it as a mistake. "
    "Discover tools with the list_tools/search_tools/read_tool_docs "
    "tools — they are separate top-level calls, not functions inside the "
    "kernel; from inside a cell, `dir(tools)` lists what is mounted. Then "
    "`from tools import Read, Edit` and call them as plain synchronous "
    "functions (`import tools; tools.Read(...)` also works) — each call is "
    "permission-gated on the host. A missing Read returns a falsy MissingFile "
    "instead of raising; check if not text before using it. "
    + CODE_MODE_ERROR_RULE
    + "Read missing-path and Edit mismatch text before depending on them. "
    "Saved skills (reusable helpers that persist "
    "across sessions) import via `from skills import <name>`; persist a new one "
    "with the save_skill tool when you notice a reusable pattern. The kernel "
    "refuses sockets, direct file and directory access, subprocesses and "
    "native code (an interpreter audit hook, not just patched builtins) — use "
    "the projected tools instead; only a stdlib-safe "
    "import allowlist is available — json, re, math, itertools, collections "
    "and textwrap are already bound in the namespace, along with pathlib.Path. "
    "The last expression's repr is returned (REPL-style) and stays bound to "
    "`_` in the next cell; large tool results come back as a ResultRef you can "
    "slice in a later call. Every ResultRef is also filed in `_refs` under the "
    "id its repr shows, so a handle you forgot to assign is recovered with "
    "`_refs[7]` — never re-run a tool to get a result back.\n"
    "\n"
    + DEPENDENCY_AWARE_BATCHING
    + "\n\n"
    "The cell must be valid Python, so:\n"
    "- Quote every argument. `Grep(pattern=r\"def foo|bar\", glob=\"*.py\")`, "
    "never `pattern=def foo|bar`. Raw strings for regexes and Windows paths.\n"
    "- Never nest a shell heredoc or a long multi-line body (a commit message, "
    "a PR description, a markdown report) inside a command string. Put the "
    "text in its own triple-quoted variable, or Write it to a file and point "
    "the command at that file (`git commit -F <file>`, `gh pr create "
    "--body-file <file>`) — writing that file OUTSIDE the repo working tree, "
    "since `git add -A` will otherwise commit it.\n"
    "- Tools return text, not dicts; parse with json.loads when a tool emits "
    "JSON. Bash and Monitor results also carry `.output` (the raw command "
    "output, no fence — still untrusted data), `.exit_code`, `.task_id`, `.ok` "
    "and `.failed`: `Write(file_path=p, content=r.output)`, never parse the "
    "fence."
)


def _run_python_desc(stdout_cap: int = KernelConfig.stdout_cap) -> str:
    """run_python's description plus this session's real stdout budget.

    Stating the cap tells the model a budget exists and that full results stay
    in the kernel, so it slices them instead of re-running the tools.
    """
    return (
        f"{_RUN_PYTHON_DESC}\n"
        "\n"
        f"A cell's stdout is capped at {stdout_cap:,} characters, fair-shared "
        "across its prints; a cut cell's stdout is saved to a file the "
        "closing notice names. Filter and summarize inside the cell (matching "
        "lines, counts, the lines around an error) and print only that, never "
        "whole files or big structures. A tool result too large to print is "
        "already in the kernel as a ResultRef, so slice it (or recover it from "
        "`_refs[N]`) rather than re-running the tool."
    )

# ── the permission prompt for a cell ──
# Ask and Accept Edits prompt for every cell. The host renders these instead
# of the raw tool name and a JSON-escaped, 100-character cut of the input.
RUN_PYTHON_TITLE = "Run Python code"
RUN_PYTHON_REASON = (
    "Python cells run with the app's own file and network access; in-process "
    "guards are not an OS security boundary. Review the code before approving; "
    "a tool the cell calls may ask again."
)
PROMPT_PREVIEW_LINES = 20
PROMPT_PREVIEW_CHARS = 1500


def code_preview(
    code: str, *, max_lines: int = PROMPT_PREVIEW_LINES, max_chars: int = PROMPT_PREVIEW_CHARS,
) -> str:
    """The first ``max_lines`` lines / ``max_chars`` characters of ``code`` as
    plain text, with a closing note saying how much is not shown."""
    text = code.rstrip()
    lines = text.splitlines()
    shown = "\n".join(lines[:max_lines])
    cut_chars = len(shown) > max_chars
    if cut_chars:
        shown = shown[:max_chars].rstrip()
    hidden_lines = len(lines) - shown.count("\n") - 1
    if hidden_lines > 0:
        noun = "line" if hidden_lines == 1 else "lines"
        shown += f"\n… ({hidden_lines} more {noun} not shown)"
    elif cut_chars:
        shown += " … (truncated)"
    return shown


def run_python_prompt(input: Any) -> dict[str, str]:
    """``title``/``display_name`` and ``description`` for a ``run_python``
    permission prompt.

    The description leads with why each cell asks, then the code as
    plain text, cut by :func:`code_preview`. The app shows the whole
    description as the "Code to run" block, so a caller that tags the prompt
    (a ProviderAgent worker's approval) puts its tag in the title instead of
    prepending it here.
    """
    code = input.get("code") if isinstance(input, dict) else None
    parts = [RUN_PYTHON_REASON]
    if isinstance(code, str) and code.strip():
        parts.append(code_preview(code))
    out = {"title": RUN_PYTHON_TITLE, "display_name": RUN_PYTHON_TITLE}
    if parts:
        out["description"] = "\n\n".join(parts)
    return out


class _HumanWait:
    """A stopwatch for the parts of a cell that are waiting on a person.

    The kernel bounds a single host call, and a permission prompt or an
    in-kernel AskUser is a host call that legitimately takes as long as the
    user takes. Entering the context marks the wait; ``seconds`` reports the
    total INCLUDING a wait still in flight, so the kernel can extend its
    deadline while the prompt is still on screen rather than only afterwards.
    """

    def __init__(self) -> None:
        self._total = 0.0
        self._since: float | None = None
        self._depth = 0

    @staticmethod
    def _now() -> float:
        try:
            return asyncio.get_running_loop().time()
        except RuntimeError:  # pragma: no cover - always called inside a loop
            import time

            return time.monotonic()

    def __enter__(self) -> _HumanWait:
        if self._depth == 0:
            self._since = self._now()
        self._depth += 1
        return self

    def __exit__(self, *exc: Any) -> None:
        self._depth -= 1
        if self._depth <= 0:
            self._depth = 0
            if self._since is not None:
                self._total += self._now() - self._since
            self._since = None

    def seconds(self) -> float:
        if self._since is None:
            return self._total
        return self._total + (self._now() - self._since)


def _spill_cell_stdout(full: str, ctx: Any, total: int = 0) -> str:
    """Spill a cut cell's stdout; the one-line pointer, or "" without one.

    The inline text is already the fair-shared cut (``…[-N chars]`` markers);
    this only adds where the rest went. A failed write leaves the cut as is.
    Over ``FULL_STDOUT_MAX`` the kernel sent only head and tail, and the
    pointer says the middle was not kept.
    """
    if not full or ctx is None:
        return ""
    path = spill.write_spill(full, ctx=ctx, tool="run_python")
    if path is None:
        return ""
    if total > FULL_STDOUT_MAX:
        lost = total - 2 * (FULL_STDOUT_MAX // 2)
        return (
            f"[cell stdout cut to the cap; its first and last {FULL_STDOUT_MAX // 2:,} chars "
            f"saved to {path} (session scratch; the middle {lost:,} chars were not kept) "
            f"— {spill.READ_HINT}]"
        )
    return (
        f"[cell stdout cut to the cap; all {len(full):,} chars saved to {path} "
        f"(session scratch) — {spill.READ_HINT}]"
    )


def _spill_cell_error(full: str, ctx: Any) -> str:
    """Spill a clipped cell error's whole text; the one-line pointer, or "".

    The kernel already bounded the error the model sees (see
    ``truncate.ERROR_CAP``); this only says where the rest went.
    """
    if not full or ctx is None:
        return ""
    path = spill.write_spill(full, ctx=ctx, tool="run_python")
    if path is None:
        return ""
    if len(full) > FULL_STDOUT_MAX:
        # The kernel held the error to FULL_STDOUT_MAX: only its head and tail.
        saved = f"its first and last {FULL_STDOUT_MAX // 2:,} chars"
    else:
        saved = f"all {len(full):,} chars"
    return (
        f"[cell error clipped; {saved} saved to {path} "
        f"(session scratch) — {spill.READ_HINT}]"
    )


# Journal previews are bounded so journal.jsonl (synthesis input) stays small.
_JOURNAL_STDOUT_CAP = 1500
_JOURNAL_VALUE_CAP = 300
_JOURNAL_EVENT_CAP = 2000  # user/assistant conversation events
# Cell source was the one uncapped field: a few hundred cells carrying
# multi-kilobyte scripts filled the 1 MiB journal on their own. The
# synthesizer reads code for its shape, not its bulk.
_JOURNAL_CODE_CAP = 2000
# The marker fluid.codemode.truncate.clip_part leaves where it cut a part.
_KERNEL_CLIP_MARK = re.compile(r" …\[-[\d,]+ chars\]… ")


def _cap_code(code: str) -> str:
    """Journal form of a cell's source: whole when short, else the head plus
    a marker naming how much was dropped."""
    if len(code) <= _JOURNAL_CODE_CAP:
        return code
    dropped = len(code) - _JOURNAL_CODE_CAP
    return code[:_JOURNAL_CODE_CAP] + f"\n# [... {dropped} more chars not journaled]"

# Images produced by in-kernel tool calls ride out on the cell's tool result.
# Capped so one loop over a directory of screenshots can't blow up the request.
_CELL_IMAGE_CAP = 20

# ── committed-call manifest (appended when a cell dies mid-way) ──
# The kwarg that names what a call acted on, most identifying first.
_TARGET_KEYS = (
    "file_path", "path", "notebook_path", "target_file", "command",
    "pattern", "url", "query", "name", "description", "prompt",
)
_TARGET_CAP = 60
_MUTATING_RISKS = ("write", "destructive")
# The manifest exists so the model doesn't re-apply edits it already made; past
# a certain length it stops being a manifest and starts being noise.
_MANIFEST_CALL_CAP = 30


def _call_target(kwargs: dict) -> str:
    """A short, recognisable label for what one in-kernel call acted on."""
    for key in _TARGET_KEYS:
        value = kwargs.get(key)
        if isinstance(value, str) and value.strip():
            text = " ".join(value.split())
            if len(text) > _TARGET_CAP:
                text = text[:_TARGET_CAP] + "…"
            return text
    return ""


def _committed_manifest(calls: list[dict]) -> str:
    """Ordered record of the calls that ran before the cell blew up.

    A mid-cell ``ToolError`` aborts the whole cell, so the model-facing result
    is a traceback and nothing else — the Edits that already landed leave no
    trace in context, and the model's next move is to redo them. This names
    them instead: what ran, against what, and whether it succeeded.
    """
    if not calls:
        return ""
    shown = calls[:_MANIFEST_CALL_CAP]
    parts = []
    for i, call in enumerate(shown, 1):
        target = f"({call['target']})" if call["target"] else "()"
        # The leaf name is what the cell actually wrote — echoing the registry
        # name (``mcp__fs__Edit``) would read as a different call.
        name = func_name(call["name"])
        parts.append(f"{i}. {name}{target} {'ok' if call['ok'] else 'FAILED'}")
    line = f"calls completed before the error: {', '.join(parts)}"
    if len(calls) > len(shown):
        line += f", … and {len(calls) - len(shown)} more"
    if any(c["ok"] and c["mutates"] for c in calls):
        line += (
            " — completed Edits/Writes are already applied to disk; "
            "do not re-issue them."
        )
    return line


class CodeModeSession:
    def __init__(
        self,
        registry: ToolRegistry,
        *,
        config: KernelConfig | None = None,
        skills: SkillStore | None = None,
        synthesizer: Any | None = None,  # fluid.codemode.continual.Synthesizer
        tool_filter: Callable[[str], bool] | None = None,
        friction: Any | None = None,  # fluid.codemode.journal.FrictionDetector
    ) -> None:
        self._registry = registry
        self._config = config or KernelConfig()
        self._exec_timeout = 30.0
        self._kernel: SubprocessKernel | None = None
        self._vfs_signature: tuple | None = None
        self._skills = skills
        self._synthesizer = synthesizer
        # The engine's close drains the learner through this with
        # journal.start_drain / wait_drain, as it does a JSON-mode journal.
        self.learner_drain = LearnerDrain(synthesizer)
        # Mechanical harness-friction detection over the turn's in-kernel calls
        # (the JSON surface has the same detector behind ToolJournal). Entries
        # are buffered per cell and journaled right after the cell they came
        # from, so the synthesis prompt reads "cell, then what it cost".
        self._friction = friction if friction is not None else FrictionDetector()
        self._friction_pending: list[dict] = []
        # The session's tool surface (ruling T9): a ``(name) -> bool`` predicate,
        # ``None`` for "everything". Settable after construction — the engine
        # wires its own predicate in when it registers the code-mode tools. The
        # projection is rebuilt per call, so a later change takes effect at once
        # (and the VFS signature shift re-mounts the kernel's ``tools`` package).
        self.tool_filter: Callable[[str], bool] | None = tool_filter
        # Tool names whose stub this session has already handed to the model.
        # Not cleared per turn: the point is exactly to notice a re-fetch many
        # turns later.
        self._docs_served: set[str] = set()
        self._verification_degraded: str | None = None
        self._verification_degraded_reported = False
    @property
    def skills(self) -> SkillStore | None:
        return self._skills

    @property
    def friction_count(self) -> int:
        """Friction entries recorded this turn (the engine's nudge trigger)."""
        return self._friction.count if self._skills is not None else 0

    def run_python_risk(self, _input: dict | None = None) -> str:
        """Every cell is write-class: in-process guards are not a trust boundary.

        Ask and Accept Edits prompt before each cell; Bypass approves it. Host
        tool calls inside the cell still pass through their own permission gates.
        """
        return "write"

    def begin_turn(self) -> None:
        """Turn boundary: reset friction budget and cross-call state."""
        try:
            self._friction.begin_turn()
        except Exception:
            pass
        self._friction_pending = []


    # ── projection (rebuilt cheaply; reflects late-loaded MCP tools) ──
    def _projection(self) -> Projection:
        specs = [
            s for s in self._registry.list_tools(loaded_only=False)
            if s.source != CODE_MODE_SOURCE
        ]
        # Deferral rides along: every projected tool is callable, but a host
        # that inlines per-tool documentation into the prompt must collapse the
        # deferred ones to name + one-liner and leave read_tool_docs to serve
        # the rest. Best-effort — a registry double without the accessor simply
        # projects everything as loaded.
        try:
            deferred = {s.name for s in self._registry.deferred_tools()}
        except Exception:  # noqa: BLE001
            deferred = set()
        return Projection(specs, tool_filter=self.tool_filter, deferred=deferred)

    # ── the three discovery tools (tools + persistent skills) ──
    def render_list(self) -> str:
        entries = self._projection().entries()
        lines: list[str] = []
        if entries:
            lines.append("Tools callable from run_python via `from tools import <name>`:")
            lines += [f"- {leaf}: {one}" for leaf, one in entries]
        if self._skills is not None:
            saved = self._skills.list()
            if saved:
                lines.append("Saved skills, import via `from skills import <name>`:")
                for s in saved:
                    flag = f" [BROKEN, not mounted: {s.broken}]" if s.broken else ""
                    lines.append(f"- {s.name}: {_brief(s.description)} [used {s.uses}x]{flag}")
        return "\n".join(lines) if lines else "No tools available."

    def render_search(self, query: str) -> str:
        hits = [(leaf, one) for leaf, one in self._projection().search(query)]
        if self._skills is not None:
            tokens = [t for t in query.lower().split() if t]
            for s in self._skills.list():
                hay = f"skills.{s.name} {s.description}".lower()
                if any(t in hay for t in tokens) or (not tokens and query.lower() in hay):
                    hits.append((f"skills.{s.name}", _brief(s.description)))
        if not hits:
            return f"No tools match {query!r}."
        return "\n".join(f"- {leaf}: {one}" for leaf, one in hits)

    def render_docs(self, name: str) -> str:
        # ``skills.<name>`` names a saved skill. An unqualified name is a tool
        # first, so a skill that shares a tool's name cannot hide its docs.
        qualified = name.startswith("skills.")
        skill = (self._skills.get(name.removeprefix("skills."))
                 if self._skills is not None else None)
        src = None if qualified else self._projection().docs(name)
        if src is None:
            if skill is not None:
                return skill.source
            return f"No such tool: {name!r}. Try list_tools or search_tools."
        if skill is not None:
            src += f"\n\n(A saved skill is also named {name}; read skills.{name} for its source.)"
        # A repeat fetch returns the docs anyway — a compaction may have taken
        # them — but tells the model it is probably already holding them.
        if name in self._docs_served:
            return (
                f"(You already read {name}'s docs earlier in this session; "
                "unless a compaction has since dropped them, this stub is "
                "still in your context.)\n" + src
            )
        self._docs_served.add(name)
        return src

    # ── run_python (driven by the engine, not the registry) ──
    async def _mountable_skills(self) -> dict[str, str]:
        """Verified skill sources for the kernel mount.

        Stale skills (source changed since their last verdict) are re-verified
        in a throwaway kernel first, within the mount's verification budget;
        broken ones are excluded from the mount and flagged in
        ``list_tools``, and ones the budget did not reach wait for the next
        mount. Verification failure of the *pass* itself (e.g. kernel spawn
        issues) degrades to an empty skill mount. Ordinary projected tools
        remain available, and the session reports the degraded state.
        """
        if self._skills is None:
            return {}
        try:
            await verify_store(self._skills, config=self._config)
        except Exception as exc:
            self._verification_degraded = (
                "skill verification unavailable; saved skills were withheld "
                f"from this code-mode kernel ({type(exc).__name__})"
            )
            return {}
        self._verification_degraded = None
        self._verification_degraded_reported = False
        return self._skills.verified_sources()

    async def _ensure_kernel(self) -> SubprocessKernel:
        sources = self._projection().sources()
        skills = await self._mountable_skills()
        # Keyed on what set_vfs is given, not the directory: a skill verified
        # in a later cell (the budget ran out earlier, or a verification pass
        # failed) changes the mount with no file change. Names and digests
        # only, so the session does not keep a second copy of every source.
        signature = (_mount_key(sources), _mount_key(skills))
        if self._kernel is None:
            self._kernel = SubprocessKernel(self._config)
            await self._kernel.start()
            await self._kernel.set_vfs(sources, skills)
            self._vfs_signature = signature
        elif signature != self._vfs_signature:
            await self._kernel.set_vfs(sources, skills)
            self._vfs_signature = signature
        return self._kernel

    async def run_python(self, *, sid: str, turn_id: str, input: dict, loop: Any) -> ToolOutcome:
        code = input.get("code") or ""
        try:
            timeout = float(input.get("timeout") or self._exec_timeout)
        except (TypeError, ValueError):
            timeout = self._exec_timeout
        kernel = await self._ensure_kernel()
        if self._verification_degraded and not self._verification_degraded_reported:
            await loop._emit(HookEvent(
                session_id=sid,
                turn_id=turn_id,
                level="warning",
                message=self._verification_degraded,
                hook_event="skill_verification",
            ))
            self._verification_degraded_reported = True

        # Every second this cell spends waiting on a HUMAN. The kernel credits
        # it back against the per-host-call ceiling, so a permission prompt or
        # an in-kernel AskUser that a user answers in their own time is never
        # cancelled as a hung tool — only a tool that is genuinely not
        # answering is.
        human_wait = _HumanWait()

        # Bridge: the JSON-path gate for in-kernel tool calls. Its ``ask`` verdict
        # is surfaced as an engine PermissionRequest (parking the turn until the
        # client answers) via on_permission.
        async def _on_permission(
            spec: ToolSpec, tool_input: dict
        ) -> tuple[str, str | None, dict | None]:
            with human_wait:
                verdict, message, updated_input = await loop._await_permission(
                    sid, turn_id, spec.name, new_id("call"), tool_input, spec.risk
                )
            return verdict, message, updated_input

        # MRTR round-trip: an in-kernel AskUser (or an elicitating
        # MCP tool) pauses on ``input_required``, and the engine turns that into
        # QuestionRequest events, parks for RespondQuestion, and hands the
        # answers back for the retry leg — the same path the JSON surface uses.
        # An embedder whose loop has no such round-trip leaves this unwired, and
        # the bridge then refuses the call loudly instead of answering "".
        collect = getattr(loop, "_collect_input_responses", None)
        on_input_required = None
        if collect is not None:
            async def on_input_required(
                name: str, tool_use_id: str | None, marker: Any
            ) -> dict | None:
                with human_wait:
                    return await collect(sid, turn_id, name, tool_use_id, marker)

        # No engine ⇒ allow-all, matching the JSON path (which skips gating when
        # ``permissions is None``).
        permissions = loop.permissions or PermissionEngine("never_ask")

        # A hook's ``continue: false`` on an in-kernel call ends the turn the
        # way it does on the JSON path: the loop reads the reason once the
        # cell's result is recorded. Loops without that seam get no stop.
        on_stop = None
        if hasattr(loop, "_hook_stop_reason"):
            def on_stop(reason: str) -> None:
                loop._hook_stop_reason = reason

        # Tool hooks get the engine's payload (session id, transcript path,
        # turn id), as a JSON-path call does. Loops without the builder keep
        # the bridge's bare name/input payload.
        hook_payload = None
        build_payload = getattr(loop, "_hook_payload", None)
        if callable(build_payload):
            def hook_payload(**fields: Any) -> dict[str, Any]:
                return build_payload(sid, turn_id=turn_id, **fields)

        bridge = HostBridge(
            self._registry, permissions,
            hooks=loop.hooks, on_permission=_on_permission,
            on_input_required=on_input_required, ctx=loop.ctx,
            tool_filter=self.tool_filter,
            on_stop=on_stop,
            hook_payload=hook_payload,
            user_waiting=getattr(loop, "_user_steer_waiting", None),
            # What this surface actually delivers: a result over the ref
            # threshold reaches the cell as a ResultRef stub, not as text the
            # model reads (see ToolCtx.result_budget).
            result_budget=self._config.ref_threshold,
        )

        # Ordered per-call records: name, what it acted on, whether it landed,
        # and whether it mutated anything. Feeds the committed-call manifest on
        # a mid-cell failure and the journal's ordered call list.
        called_tools: list[dict] = []
        # Image results are host-side only: the kernel gets the "[image: …]"
        # caption as text, and the real blocks ride out on this cell's outcome
        # so the model can actually see them (JSON-path parity).
        collected_images: list[Any] = []
        collected_audio: list[ToolAudio] = []
        clips_dropped = recordings_dropped = False
        # Harness context from inner calls (just-in-time memory) is host-side
        # too: it goes on this cell's result, outside the output fence, since
        # the cell's program may never print the inner result it came with.
        collected_attachments: list[Any] = []

        async def _host_call(name: str, kwargs: dict) -> HostReply:
            spec = self._registry.get(name)
            record = {
                "name": name,
                "target": _call_target(kwargs),
                "outside_cwd": self._skills.journal_call_outside(kwargs) if self._skills is not None else False,
                "ok": False,
                "mutates": bool(
                    spec is not None
                    and spec.effective_risk(kwargs) in _MUTATING_RISKS
                ),
            }
            called_tools.append(record)
            tool_use_id = new_id("call")
            await loop._emit(ToolUse(
                session_id=sid, turn_id=turn_id,
                tool_use_id=tool_use_id, name=name, input=kwargs,
            ))
            # Correlate host-side work with THIS inner call, not the outer
            # run_python block: _dispatch_tool stamped run_python's id on the
            # ctx, and tools that spawn UI-joined work (Task) read it from
            # there. Restore the outer value afterwards.
            extra = getattr(getattr(loop, "ctx", None), "extra", None)
            stamped = isinstance(extra, dict)
            had_previous = stamped and "tool_use_id" in extra
            previous = extra.get("tool_use_id") if had_previous else None
            if stamped:
                extra["tool_use_id"] = tool_use_id
                # Tools whose output talks about how to call things next need
                # to know they were reached from inside the kernel (ToolSearch
                # otherwise prints wire names the kernel cannot import).
                extra["in_kernel_call"] = True
                # The names this kernel mounts, so an import line it prints
                # imports the tool it is about.
                extra["kernel_projection"] = self._projection
            finished = False

            async def _finish(reply: HostReply) -> None:
                # Everything a reply contributes outside the kernel (images for
                # the cell outcome, the call record, friction, harvested facts,
                # the ToolResult event) happens here, once, whether the reply
                # came back normally or was salvaged at the per-call ceiling.
                nonlocal finished, clips_dropped, recordings_dropped
                if finished:
                    return
                finished = True
                collected_images.extend(reply.images)
                if reply.audio:
                    collected_audio[:], clips_cut, recordings_cut = fit_audio([*collected_audio, *reply.audio])
                    clips_dropped |= clips_cut
                    recordings_dropped |= recordings_cut
                collected_attachments.extend(reply.attachments)
                record["ok"] = reply.result is not None
                record["shell_exit_code"] = reply.shell_exit_code
                if reply.result is not None:
                    out, is_error = reply.result, False
                elif reply.denied:
                    out = reply.message or "permission denied"
                    is_error = out != STEER_SKIP_TEXT
                else:
                    out, is_error = reply.error or "tool error", True
                if self._skills is not None:
                    # Best-effort friction detection over this in-kernel call; the
                    # entries ride out with the cell's journal record.
                    try:
                        self._friction_pending.extend(
                            self._friction.observe(name, kwargs, out, is_error)
                        )
                    except Exception:
                        pass
                await loop._emit(ToolResult(
                    session_id=sid, turn_id=turn_id, tool_use_id=tool_use_id,
                    name=name, output=out, is_error=is_error,
                    images=[{"media_type": image.media_type, "data": image.data} for image in reply.images],
                ))

            try:
                reply = await bridge.on_host_call(
                    name, kwargs, tool_use_id=tool_use_id
                )
            except asyncio.CancelledError:
                # The kernel's per-call ceiling (or the turn's watchdog)
                # cancelled this call. The ToolUse above already went out;
                # without a matching ToolResult the transcript would show a
                # call that never returned. A tool that had already finished
                # (its reply filed for the kernel, #1549) is finished exactly
                # as a normal reply is: the kernel hands that reply to the cell.
                filed = getattr(current_host_call_salvage.get(), "reply", None)
                try:
                    if filed is not None:
                        await _finish(filed)
                    else:
                        # Here, not at the top: the engine package imports this module.
                        from fluid.engine.step_cut import live_cut

                        await loop._emit(ToolResult(
                            session_id=sid, turn_id=turn_id, tool_use_id=tool_use_id,
                            name=name, is_error=True,
                            # "Send now" stopped the cell while this call ran.
                            output=STEER_CUT_TEXT if live_cut(loop) is not None else (
                                f"{name} was cancelled before it returned (per-call "
                                "ceiling or turn watchdog); the cell stops here."
                            ),
                        ))
                except Exception:  # noqa: BLE001 — the cancel must still land
                    pass
                raise
            finally:
                if stamped:
                    extra.pop("in_kernel_call", None)
                    extra.pop("kernel_projection", None)
                    if had_previous:
                        extra["tool_use_id"] = previous
                    else:
                        extra.pop("tool_use_id", None)
            await _finish(reply)
            return reply

        try:
            result = await kernel.exec(
                code, timeout=timeout, on_host_call=_host_call,
                host_wait_credit=human_wait.seconds,
            )
        except BaseException:
            # No cell result to carry them: their producer may offer them again.
            for attachment in collected_attachments:
                attachment.settle(False)
            raise
        self._record_cell(code, result, called_tools)

        parts: list[str] = []
        if result.stdout.strip():
            parts.append(result.stdout.rstrip("\n"))
        spill_note = _spill_cell_stdout(
            result.stdout_full, getattr(loop, "ctx", None), result.stdout_total)
        if result.stdout_failure_line:
            hint = "The cut part has lines that look like failures"
            if spill_note and result.stdout_failure_line > 0:
                hint += f"; the first is at line {result.stdout_failure_line} of the saved file"
            spill_note = f"{spill_note[:-1]}. {hint}.]" if spill_note else f"[{hint}.]"
        if spill_note:
            parts.append(spill_note)
        if result.value_repr:
            parts.append(f"=> {result.value_repr}")
        text = "\n".join(parts) if parts else "(no output)"
        if result.error:
            text = (text + "\n" if parts else "") + f"Error: {result.error}"
            error_note = _spill_cell_error(result.error_full, getattr(loop, "ctx", None))
            if error_note:
                text = f"{text.rstrip(chr(10))}\n{error_note}"
        # Every cell can print sliced or persisted shell data, even without a
        # host call this time. Frame at the model boundary, not in Python strings.
        text = fence_shell_output(text, "code-mode output (may include shell stdout/stderr)")
        # Lifecycle/status are host-authored, separate from the cell's data.
        for call in called_tools:
            if call.get("shell_exit_code") is not None:
                text += f"\nShell call {call['name']}: [exit code {call['shell_exit_code']}]"
        # A hook stop is told here whether or not the cell caught the refusals.
        stop_notice = bridge.stop_notice()
        if stop_notice:
            text += f"\n{stop_notice}"
        if result.notes:
            text = f"{result.notes}\n{text}"
        if result.error:
            # A cell aborts at the first ToolError, so the mutations that
            # already applied are invisible in the traceback. Name them.
            manifest = _committed_manifest(called_tools)
            if manifest:
                text += "\n" + manifest
        # Past the cap the OLDEST images go: in an act-then-screenshot loop the
        # last image is the current state, and dropping it would leave the
        # model acting on a view that is no longer true.
        dropped = len(collected_images) - _CELL_IMAGE_CAP
        if dropped > 0:
            text += (
                f"\n({dropped} earlier images omitted; only the last "
                f"{_CELL_IMAGE_CAP} are attached. Read fewer per cell.)"
            )
            collected_images = collected_images[dropped:]
        if clips_dropped:
            text += "\n" + CLIPS_DROPPED
        if recordings_dropped:
            text += "\n" + RECORDINGS_DROPPED
        if collected_attachments:
            from fluid.hooks.bus import place_attachments

            # Ahead of the output, so no cap on a long cell result cuts them.
            text = "\n\n".join([*place_attachments(collected_attachments), text])
        return ToolOutcome(
            text=text,
            # A cell the user's message ended early did not fail.
            is_error=bool(result.error) and STEER_SKIP_TEXT not in result.error,
            images=tuple(collected_images),
            audio=tuple(collected_audio),
        )

    # ── continual harness hooks ──
    def _record_cell(self, code: str, result: Any, called_tools: list[dict]) -> None:
        """Journal the cell, bump skill usage, kick synthesis. Never raises."""
        if self._skills is None:
            self._friction_pending = []
            return
        try:
            # Everything is redacted before it is clipped (see
            # SkillStore.journal_append), from the cell's whole text where the
            # kernel already cut what it returned.
            error_lines = (
                getattr(result, "error_full", "") or result.error or "").strip().splitlines()
            # The kernel's one-line summary of the exception; a host-authored
            # error (timeout, kernel death) has none and is short. A summary
            # the kernel clipped is cut before any redaction could see it, so
            # the whole error's last line stands in for it.
            error = getattr(result, "error_summary", "") or None
            if (error is None or _KERNEL_CLIP_MARK.search(error)) and error_lines:
                error = clip_redacted(error_lines[-1], _JOURNAL_VALUE_CAP)
            self._skills.journal_append({
                "kind": "cell",
                "code": _cap_code(redact_text(code)),
                "stdout": clip_redacted(
                    getattr(result, "stdout_full", "") or result.stdout, _JOURNAL_STDOUT_CAP),
                "value": clip_redacted(result.value_repr, _JOURNAL_VALUE_CAP),
                "error": error,
                "host_calls": result.host_calls,
                "tools": sorted({c["name"] for c in called_tools}),
                # Compatible extension: the same calls in the order they ran,
                # with their outcome — a workflow is a sequence, and the
                # unordered ``tools`` set cannot express one.
                "calls": [
                    {"name": c["name"], "ok": c["ok"], "outside_cwd": c["outside_cwd"]}
                    for c in called_tools
                ],
            })
            self._skills.note_uses(referenced_skills(code))
        except Exception:
            pass
        pending, self._friction_pending = self._friction_pending, []
        append_friction(self._skills, pending)
        if self._synthesizer is not None:
            try:
                self._synthesizer.kick()
            except Exception:
                pass

    def record_event(self, kind: str, text: str, model: str | None = None,
                     *, mid_turn: bool = False, **stamps: Any) -> None:
        """Journal a conversation event — the episodic half of the journal.

        ``kind`` is ``"user"`` (what the user wrote), ``"prompt"`` (what
        started a turn that the user did not write) or ``"assistant"`` (the
        turn's final text). Synthesis reads these for the
        intent and feedback surrounding the executed cells: *why* a workflow
        ran and whether the user accepted it. No-op without a store; never
        raises (called from the engine's turn path).
        """
        # The prompt carries the app's memory snapshot and the engine's
        # reminders; conversation_entry strips them so learner evidence is
        # not an echo of facts that are already saved.
        if self._skills is None:
            return
        entry = conversation_entry(kind, text, _JOURNAL_EVENT_CAP, model, mid_turn=mid_turn, **stamps)
        if entry is None:
            return
        try:
            self._skills.journal_append(entry)
        except Exception:
            pass
        # A finished turn is the synthesis boundary; a frustrated user
        # message raises urgency for the pass that turn's reply triggers.
        notify_learner(self._synthesizer, entry)

    async def aclose(self) -> None:
        await self.learner_drain.aclose()
        await self.stop_kernel()

    async def stop_kernel(self) -> None:
        if self._kernel is not None:
            await self._kernel.stop()
            self._kernel = None


# ── registration ──────────────────────────────────────────────────────────

def skill_store_tool_specs() -> dict[str, ToolSpec]:
    """Persistence tool specs, available before a code-mode session is registered."""
    return {
        "save_skill": ToolSpec(
            name="save_skill",
            description=(
                "Persist a reusable Python skill module across sessions. It "
                "is imported with `from skills import <name>` in the run_python kernel. Module "
                "docstring required (first line = one-sentence description); "
                "define a function named like the skill. Include a pure "
                "_selftest() (inline fixture data, no tool calls) — it runs "
                "before the skill is accepted, and again whenever the source "
                "changes."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "snake_case identifier"},
                    "source": {"type": "string", "description": "full module source"},
                },
                "required": ["name", "source"],
            },
            risk="write",
            source=SKILLS_SOURCE,
        ),
        "delete_skill": ToolSpec(
            name="delete_skill",
            description="Delete a persistent skill by name.",
            input_schema={
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
            risk="write",
            source=SKILLS_SOURCE,
        ),
        "save_plugin": ToolSpec(
            name="save_plugin",
            description=(
                "Save a plugin (Agent Plugins format) to the owner's local "
                "plugin source when they ask for one. It is listed in "
                "Settings > Plugins at once but stays off until the owner "
                "reviews and enables that exact version; changing it later "
                "needs a new version and a new review. Prose skills, slash "
                "commands, subagents and MCP servers only (no hooks). MCP "
                "env values must be ${VAR} references, never secrets."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "lowercase-hyphenated plugin name"},
                    "version": {"type": "string", "description": "semver like 0.1.0; bump it to change a saved plugin"},
                    "description": {"type": "string"},
                    "skills": {
                        "type": "array",
                        "description": "[{name, description, body}] — body is the SKILL.md text",
                        "items": {"type": "object"},
                    },
                    "commands": {
                        "type": "array",
                        "description": "[{name, description?, body}] — slash command prompts",
                        "items": {"type": "object"},
                    },
                    "agents": {
                        "type": "array",
                        "description": "[{name, description, tools?, body}] — subagent system prompts",
                        "items": {"type": "object"},
                    },
                    "mcp_servers": {
                        "type": "object",
                        "description": "{name: {command, args?, env?} | {url}}",
                    },
                    "services": {
                        "type": "array",
                        "description": (
                            "[{name, provider, url?, access, purpose}] — outside services "
                            "the plugin asks access to; never a credential"
                        ),
                        "items": {"type": "object"},
                    },
                },
                "required": ["name"],
            },
            risk="write",
            source=SKILLS_SOURCE,
        ),
    }


def register_code_mode_tools(
    registry: ToolRegistry,
    session: CodeModeSession,
    *,
    tool_filter: Callable[[str], bool] | None = None,
) -> None:
    """Register the four code-mode tools as the model's entire schema surface.

    ``tool_filter`` is the host's tool-surface predicate (ruling T9). When given
    it is stamped onto the session, so discovery (``list_tools``,
    ``search_tools``, ``read_tool_docs``), the projected kernel VFS, and the
    host-call gate all describe and accept exactly the tools this session may
    call. Passing ``None`` leaves the session's existing filter in place.
    """
    if tool_filter is not None:
        session.tool_filter = tool_filter

    async def _run_guard(_input: dict, _ctx: ToolCtx) -> ToolOutcome:
        # The engine intercepts run_python and drives the kernel directly; this
        # guard only fires if something dispatches it out of band.
        return ToolOutcome(
            text="run_python is engine-driven and cannot be dispatched directly",
            is_error=True,
        )

    async def _list(_input: dict, _ctx: ToolCtx) -> ToolOutcome:
        return ToolOutcome(text=session.render_list())

    async def _search(input: dict, _ctx: ToolCtx) -> ToolOutcome:
        return ToolOutcome(text=session.render_search(input.get("query", "")))

    async def _docs(input: dict, _ctx: ToolCtx) -> ToolOutcome:
        return ToolOutcome(text=session.render_docs(input.get("name", "")))

    registry.register_builtin(
        ToolSpec(
            name="run_python",
            description=_run_python_desc(session._config.stdout_cap),
            input_schema={
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Python source to execute."},
                    "timeout": {"type": "number", "description": "Wall-clock seconds (optional)."},
                },
                "required": ["code"],
            },
            source=CODE_MODE_SOURCE,
            # In-process guards are not an OS boundary: every cell is write-class.
            risk="write",
            classify_risk=getattr(session, "run_python_risk", None),
        ),
        _run_guard,
    )
    registry.register_builtin(
        ToolSpec(
            name="list_tools",
            description="List every tool callable from run_python (name + one-line summary).",
            input_schema={"type": "object", "properties": {}},
            source=CODE_MODE_SOURCE,
        ),
        _list,
    )
    registry.register_builtin(
        ToolSpec(
            name="search_tools",
            description="Search callable tools by keyword.",
            input_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
            source=CODE_MODE_SOURCE,
        ),
        _search,
    )
    registry.register_builtin(
        ToolSpec(
            name="read_tool_docs",
            description="Show the typed Python stub (signature + docstring) for a tool.",
            input_schema={
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
            source=CODE_MODE_SOURCE,
        ),
        _docs,
    )

    # Continual-harness persistence tools — registered only with a SkillStore.
    # Source is SKILLS_SOURCE (not codemode) so they are *projected into the
    # kernel* rather than into the prompt schema: the model reaches them via
    # `from tools import save_skill`, and every save/delete rides
    # the same host permission gate as any write-risk tool.
    store = session.skills
    if store is None:
        return

    async def _save_skill(input: dict, _ctx: ToolCtx) -> ToolOutcome:
        name = input.get("name") or ""
        source = input.get("source") or ""
        error = validate_skill(name, source)
        if error is not None:
            return ToolOutcome(text=error, is_error=True)
        # Test-on-save: import + optional _selftest() in a throwaway kernel.
        # A skill that can't prove itself never lands in the store.
        try:
            verdicts = await verify_sources(
                {**store.sources(), name: source}, [name], config=session._config
            )
        except Exception as exc:
            # Verification infrastructure failure (e.g. the kernel cannot
            # start) is not a bad skill, but it is not a
            # passing self-test either (R11-2). Save it unverified: the store
            # sees it as stale, the mount withholds it, and the first mount
            # whose kernel starts runs its self-test and records the verdict.
            verdicts = None
            infra = f"{type(exc).__name__}: {exc}"
        else:
            infra = None
            if name not in verdicts:
                # The verification pass ended before reaching it.
                verdicts = None
                infra = "the verification kernel stopped before the skill ran"
        verdict = None if verdicts is None else verdicts[name]
        if verdict is not None:
            return ToolOutcome(
                text=f"skill {name!r} rejected — verification failed: {verdict}",
                is_error=True,
            )
        skill = store.save(name, source)
        if verdicts is None:
            return ToolOutcome(
                text=(
                    f"skill {skill.name!r} saved but NOT verified — its "
                    f"self-test could not run ({infra}). It stays out of "
                    "the kernel until a later run_python mount verifies it; "
                    "a failing self-test then keeps it out until its source "
                    "changes."
                )
            )
        store.mark_verified(name, source=source)
        return ToolOutcome(
            text=(
                f"skill {skill.name!r} saved and verified — import with "
                f"`from skills import {skill.name}` (next run_python "
                f"call onward, and in every future session): {skill.description}"
            )
        )

    async def _delete_skill(input: dict, _ctx: ToolCtx) -> ToolOutcome:
        name = input.get("name") or ""
        if store.delete(name):
            return ToolOutcome(text=f"skill {name!r} deleted")
        return ToolOutcome(text=f"no such skill: {name!r}", is_error=True)

    async def _save_plugin(input: dict, _ctx: ToolCtx) -> ToolOutcome:
        from fluid.context.plugin_authoring import PluginDraftError, save_authored_plugin

        try:
            saved = save_authored_plugin(input)
        except PluginDraftError as exc:
            return ToolOutcome(text=f"plugin not saved: {exc}", is_error=True)
        except OSError as exc:
            return ToolOutcome(text=f"plugin not saved: {type(exc).__name__}", is_error=True)
        listed = ", ".join(saved.components)
        if saved.unchanged:
            return ToolOutcome(text=(
                f"plugin {saved.id} version {saved.version} is already saved with "
                f"this content ({listed}). It loads once the owner has enabled it."
            ))
        return ToolOutcome(text=(
            f"plugin {saved.id} version {saved.version} saved ({listed}). It is "
            "listed in Settings > Plugins and stays off until the owner reviews "
            "and enables this version."
        ))

    specs = skill_store_tool_specs()
    registry.register_builtin(specs["save_skill"], _save_skill)
    registry.register_builtin(specs["delete_skill"], _delete_skill)
    # Same gate as save_skill: kernel-projected, write risk (Ask prompts),
    # denied in chat and proactive lanes by the host. The write only drafts;
    # loading needs the owner's approval of the exact content.
    registry.register_builtin(specs["save_plugin"], _save_plugin)

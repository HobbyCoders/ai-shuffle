"""PermissionEngine — approval policy × explicit rules, plus a doom-loop guard.

Two independent inputs decide whether a tool call proceeds:
- the **approval policy** axis (``never_ask`` / ``on_write`` / ``always_ask``),
  which keys off the tool's declared ``risk``;
- explicit **rules** (last-match-wins) that override the policy for specific
  tool/input patterns.

``note_execution`` is the doom-loop detector: three identical ``(name, input)``
calls in a row force one ``ask`` checkpoint (then reset), breaking the
"model repeats a failing call forever" pattern.

"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from fluid.permissions.rules import Rule, match_rule
from fluid.tools.registry import ToolSpec

log = logging.getLogger(__name__)

_WRITE_RISKS = {"write", "destructive"}


def _input_hash(input: dict[str, Any]) -> str:
    blob = json.dumps(input, sort_keys=True, default=str)
    return hashlib.sha1(blob.encode()).hexdigest()


@dataclass(frozen=True)
class Verdict:
    """One tool call's permission outcome plus where it came from.

    ``source`` is ``rule`` (a configured rule matched — ``rule`` names it),
    ``session`` (an earlier ``allow_always``), or ``policy``. ``risk`` is the
    effective risk the policy saw, after the tool's per-input classifier.
    """

    decision: str  # "allow" | "deny" | "ask"
    source: str
    risk: str
    rule: Rule | None = None

    def deny_message(self) -> str:
        """Model-facing text for a denial from this verdict."""
        if self.source == "rule" and self.rule is not None:
            return (
                f"permission denied by a configured rule (tool pattern "
                f"{self.rule.tool!r}). This call will not be allowed in this "
                "session; do not retry the same action through another tool."
            )
        return "permission denied"


NON_INTERACTIVE_DENIAL = (
    "permission denied: this non-interactive run cannot prompt. Re-run with "
    "--approval-policy never_ask, or add a permission rule for {name} in "
    ".fluid/config.toml. Do not retry the same action through another tool."
)
HOST_DENIES_UNREAD = "the saved permission rules could not be read, so this call needs your approval"
PROMPT_DENIAL = (
    "permission denied by the user at the prompt. Do not retry the same "
    "action through another tool; ask the user how to proceed if it matters."
)


def non_interactive_denial(name: str, reason: str | None = None) -> str:
    """Denial text for a responder that has nobody to ask (``fluid run``)."""
    text = NON_INTERACTIVE_DENIAL.format(name=name)
    return f"{text} ({reason})" if reason else text


class PermissionEngine:
    def __init__(
        self,
        approval_policy: str = "on_write",
        rules: list[Rule] | None = None,
        *,
        doom_loop_threshold: int = 3,
        doom_loop_threshold_for: Callable[[str], int | None] | None = None,
    ) -> None:
        assert approval_policy in ("never_ask", "on_write", "always_ask")
        self.approval_policy = approval_policy
        self.rules = rules or []
        self._threshold = doom_loop_threshold
        # Per-tool override of the repeat threshold (None = the default). For
        # tools that act on changing outside state, where the same call again
        # is ordinary work: a screenshot while a page loads, Tab or Down
        # pressed a few times, one more scroll.
        self._threshold_for = doom_loop_threshold_for
        self._last_key: tuple[str, str] | None = None
        self._streak = 0
        # Session-scoped "allow always" responses (see allow_always()).
        # tool name → labels allowed (None = every call to the tool).
        self._always_allowed: dict[str, set[str] | None] = {}
        # The rules the current permission mode installed (see set_mode_rules()),
        # kept by identity so a mode switch lifts exactly these and no
        # configured rule that happens to look the same.
        self._mode_rules: list[Rule] = []
        # Folders outside the working folder the session may edit under
        # Accept Edits: a list, or a callable returning one. The loop that
        # owns the session sets it to the session's scratch folder; a host
        # may set its own first.
        self.edit_roots: Any = None
        # A host check a person must pass before anything else may allow the
        # call: ``owner_first(spec, input) -> reason | None`` (sync or async).
        # When it gives a reason the gate asks first, before the PreToolUse
        # hooks run, and nothing that would otherwise allow (the policy, an
        # allow rule, an earlier allow_always, a hook's allow) stands in for
        # that answer; a rule's or a hook's deny still wins. None = no check.
        self.owner_first: Callable[..., Any] | None = None
        # The host's own deny rules, which the native loop and the code-mode
        # bridge read for every call nothing here denied:
        # ``await host_denies(spec, input) -> denial text | None``.
        self.host_denies: Callable[..., Any] | None = None

    async def apply_host_denies(
        self, spec: Any, input: dict[str, Any], verdict: str, hook_permission: str | None = None,
    ) -> tuple[str, str | None, str | None]:
        """``(verdict, hook permission, text)`` once :attr:`host_denies` has judged a call.

        It judges whatever decided the call (the policy, a rule, an earlier
        allow_always, a hook's allow, a pending ask), so a read-only call that
        would run without a prompt is refused too. ``text`` is the refusal, or
        the reason to ask when the check failed: doubt asks, and no hook's
        allow answers for it. ``never_ask`` has nobody to ask, so there a
        failed check only costs the hook its say.
        """
        if verdict == "deny" or self.host_denies is None:
            return verdict, hook_permission, None
        try:
            denial = await self.host_denies(spec, input)
        except Exception:  # noqa: BLE001 - doubt never allows
            log.warning("host deny check failed for %s", spec.name, exc_info=True)
            if self.approval_policy == "never_ask":
                return verdict, None, None
            return "ask", None, HOST_DENIES_UNREAD
        return ("deny", None, denial) if denial else (verdict, hook_permission, None)

    async def owner_first_reason(self, spec: Any, input: dict[str, Any]) -> str | None:
        """:attr:`owner_first`'s reason for this call, or None. A check that
        fails asks (with a generic reason) rather than letting the call by."""
        check = self.owner_first
        if check is None or spec is None:
            return None
        try:
            reason = check(spec, input)
            if inspect.isawaitable(reason):
                reason = await reason
        except Exception:  # noqa: BLE001 - doubt asks
            log.warning("owner-first check failed for %s; asking", getattr(spec, "name", "?"), exc_info=True)
            return "the host's approval check could not run, so this call needs your approval"
        return str(reason) if reason else None

    def extra_edit_roots(self) -> list[str]:
        """:attr:`edit_roots` as a list, read when an edit is judged (the
        session's id, and so its scratch folder, can arrive after the
        engine is built). Empty when it cannot be worked out."""
        roots = self.edit_roots
        try:
            return [os.fspath(root) for root in (roots() if callable(roots) else roots or ())]
        except Exception:  # noqa: BLE001 - no extra folder, so the edit asks
            return []

    def set_mode_rules(self, rules: list[Rule]) -> None:
        """Replace the rules a permission mode contributes.

        ``acceptEdits`` is ``on_write`` plus allow rules for the edit-class
        tools (``fluid.permissions.modes``); every other mode contributes
        none. The previous mode's rules are removed by identity, and the new
        ones go to the FRONT of the list: evaluation is last-match-wins, so
        every configured rule (a settings ``deny``, a config.toml rule, a
        sensitive-file ask) keeps outranking what the mode allows.
        """
        previous = {id(rule) for rule in self._mode_rules}
        kept = [rule for rule in self.rules if id(rule) not in previous]
        self._mode_rules = list(rules)
        self.rules = [*self._mode_rules, *kept]

    def evaluate(
        self, spec: ToolSpec, input: dict[str, Any], *, cwd: str | None = None
    ) -> str:
        """Return ``allow`` | ``deny`` | ``ask`` for one tool call.

        ``cwd`` is the session's working folder; a rule about paths (and the
        Accept Edits allows) reads the call against it.
        """
        return self.decide(spec, input, cwd=cwd).decision

    def decide(
        self,
        spec: ToolSpec,
        input: dict[str, Any],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> Verdict:
        """Like :meth:`evaluate`, but says where the decision came from.

        The policy axis keys off the call's *effective* risk — the tool's
        ``classify_risk`` hook when it has one (Bash reports read-only
        commands as safe), its static ``risk`` otherwise. ``cwd`` lets path
        rules see the resolved spelling of a relative path, and a risk hook
        the folder a shell command starts in. ``env`` is the
        session's settings ``env`` (``ctx.extra["settings_env"]``), which its
        shells start with: a risk hook that depends on what a command finds
        there (which git is first on PATH) is asked about that environment.
        """
        from fluid.tools.child_env import launch_context

        with launch_context(env, cwd):
            risk = spec.effective_risk(input)
        rule = match_rule(self.rules, spec.name, input, cwd=cwd)
        if rule is not None:
            return Verdict(rule.decision, "rule", risk, rule)
        if self._session_allows(spec, input):
            return Verdict("allow", "session", risk)
        return Verdict(self._policy_decision(risk), "policy", risk)

    def _policy_decision(self, risk: str) -> str:
        if self.approval_policy == "never_ask":
            return "allow"
        if self.approval_policy == "always_ask":
            return "ask"
        # on_write
        return "ask" if risk in _WRITE_RISKS else "allow"

    def allow_always(
        self, name: str, scope: frozenset[str] | None = None
    ) -> None:
        """Record a session-scoped allow for ``name`` (the ``allow_always``
        permission response). Beats the policy's ask for future calls, but
        never an explicit configured rule — those keep last-match-wins.

        ``scope`` narrows the allow to labels the tool derives from the call
        (Bash: the programs it runs), so allowing ``git status`` once covers
        later ``git`` commands but not ``rm``. None covers every call."""
        if scope is None:
            self._always_allowed[name] = None
            return
        current = self._always_allowed.get(name, set())
        if current is None:
            return
        current.update(scope)
        self._always_allowed[name] = current

    def _session_allows(self, spec: ToolSpec, input: dict[str, Any]) -> bool:
        if spec.name not in self._always_allowed:
            return False
        allowed = self._always_allowed[spec.name]
        if allowed is None:
            return True
        scope = spec.scope_of(input)
        return scope is not None and scope <= allowed

    def note_execution(self, name: str, input: dict[str, Any]) -> bool:
        """Record a call; return True when it should be force-asked (doom loop).

        Three identical calls in a row trip the guard once, then the streak
        resets so the very next distinct call runs normally.
        """
        key = (name, _input_hash(input))
        if key == self._last_key:
            self._streak += 1
        else:
            self._last_key = key
            self._streak = 1
        threshold = self._threshold
        if self._threshold_for is not None:
            try:
                override = self._threshold_for(name)
            except Exception:  # a broken hook must never lower the guard
                override = None
            if isinstance(override, int) and override > threshold:
                threshold = override
        if self._streak >= threshold:
            self._streak = 0
            return True
        return False

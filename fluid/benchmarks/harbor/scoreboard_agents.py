"""The scoreboard's agents: one rule for what an outage is, for every harness.

Harbor retries a trial that ended on a provider outage and leaves it out of the
score, but it finds outages by searching the output of a failed command. Alone
that is uneven: Fluid's output includes what its tools printed, so a task about
"connection refused" looks like an outage, and Pi exits 0 after a failed model
call, so its outages look like wrong answers. Here each harness is judged only
by the last error it reports itself, with the same patterns. An error that is
the harness's own fault matches none of them and stays a failed task.
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any, override

from harbor.agents.installed.base import (
    AgentAuthenticationError,
    ApiInternalServerError,
    ApiRateLimitError,
    ApiUsageLimitError,
    ErrorPattern,
    NetworkConnectionError,
    NonZeroAgentExitCodeError,
)
from harbor.agents.installed.codex import Codex
from harbor.agents.installed.pi import Pi
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

from benchmarks.harbor.fluid_agent import _SYSTEM_PACKAGES, FluidAgent

# Safe to be broad: they only ever see an error the harness reported.
_OUTAGES = [
    ErrorPattern(
        r"sent nothing before the connection failed|connection was interrupted before the response|"
        r"stream (?:disconnected|closed|ended) before|connection error|fetch failed|socket hang up|"
        r"ECONNRE|ETIMEDOUT|error sending request|timed out", NetworkConnectionError),
    # The names cover a proxy's HTML page, which carries no "HTTP 502" wording.
    ErrorPattern(r"(?:HTTP|status:?|^\[error\]|^) *5\d\d\b|server_error|server had an error|overloaded|high demand|"
                 r"internal server error|bad gateway|service (?:temporarily )?unavailable|gateway time-?out",
                 ApiInternalServerError),
    ErrorPattern(r"(?:HTTP|status:?|^\[error\]|^) *429\b|rate_limit|too many requests", ApiRateLimitError),
    ErrorPattern(r"insufficient_quota|exceeded your current quota|out of credit or quota|billing_hard_limit",
                 ApiUsageLimitError),
    ErrorPattern(r"(?:HTTP|status:?|^\[error\]|^) *401\b|incorrect API key", AgentAuthenticationError),
]


def fluid_error(output: str) -> str:
    """The error ``fluid run`` ended on: the text after its last ``[error]`` line."""
    found = list(re.finditer(r"^\[error\] ", output, re.MULTILINE))
    return output[found[-1].start():] if found else ""


def codex_error(output: str) -> str:
    """The last error event of ``codex exec --json``: earlier ones were retried."""
    last = ""
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") in ("turn.failed", "error"):
            last = line
    return last


def pi_error(line: str) -> str:
    """The error in Pi's last assistant message, or "" when that call worked."""
    try:
        message = json.loads(line).get("message") or {}
    except (ValueError, AttributeError):
        return ""
    return str(message.get("errorMessage") or "") if message.get("stopReason") == "error" else ""


class ScoreboardCodex(Codex):
    ERROR_PATTERNS = [*Codex.ERROR_PATTERNS, *_OUTAGES]

    @override
    def _classify_exec_error(self, command: str, result: Any) -> NonZeroAgentExitCodeError:
        # Without an error event Codex never got as far as a turn: Harbor's
        # own reading of the launch output stands.
        if "codex exec" in command and (error := codex_error(result.stdout or "")):
            result = SimpleNamespace(return_code=result.return_code, stdout=error, stderr="")
        return super()._classify_exec_error(command, result)


class ScoreboardFluid(FluidAgent):
    ERROR_PATTERNS = [*FluidAgent.ERROR_PATTERNS, *_OUTAGES]

    @override
    def _classify_exec_error(self, command: str, result: Any) -> NonZeroAgentExitCodeError:
        if "fluid run" in command:
            result = SimpleNamespace(return_code=result.return_code, stdout=fluid_error(result.stdout or ""), stderr="")
        return super()._classify_exec_error(command, result)


class ScoreboardPi(Pi):
    ERROR_PATTERNS = [*Pi.ERROR_PATTERNS, *_OUTAGES]

    @override
    async def install(self, environment: BaseEnvironment) -> None:
        # Harbor installs fewer system packages for Pi than for Codex, and
        # those pull in a compiler and python3 that a model finds on PATH.
        await self.ensure_system_dependencies(environment, _SYSTEM_PACKAGES)
        await super().install(environment)

    @override
    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        try:
            await super().run(instruction, environment, context)
        except NonZeroAgentExitCodeError as failed:
            await self._raise_outage(environment, failed)
            raise NonZeroAgentExitCodeError(str(failed)) from failed
        await self._raise_outage(environment, None)

    async def _raise_outage(self, environment: BaseEnvironment, failed: Exception | None) -> None:
        log = self.environment_logs_dir / self._OUTPUT_FILENAME
        last = await self.exec_as_agent(
            environment,
            command=f"grep '\"type\":\"message_end\"' {log} | grep '\"stopReason\":' | tail -n 1 || true")
        error = pi_error((last.stdout or "").strip())
        if not error:
            return
        found = self._classify_exec_error("pi", SimpleNamespace(return_code=1, stdout=error, stderr=""))
        if type(found) is not NonZeroAgentExitCodeError:
            raise found from failed

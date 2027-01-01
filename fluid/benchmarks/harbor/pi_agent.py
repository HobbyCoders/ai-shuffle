"""Harbor's own Pi agent, starting from the same machine as the other harnesses.

Harbor installs fewer system packages for Pi than for Codex or Claude Code, and
those packages pull in a compiler and python3 that a model can find on PATH.
Nothing else about Harbor's agent is changed.
"""

from __future__ import annotations

from typing import override

from harbor.agents.installed.pi import Pi
from harbor.environments.base import BaseEnvironment

from benchmarks.harbor.fluid_agent import _SYSTEM_PACKAGES


class PiAgent(Pi):
    @override
    async def install(self, environment: BaseEnvironment) -> None:
        await self.ensure_system_dependencies(environment, _SYSTEM_PACKAGES)
        await super().install(environment)

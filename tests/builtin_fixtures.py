"""Real shipped rows for retirement tests (not arbitrary/customized built-ins)."""
import json
from pathlib import Path

from app.db import database

# The built-ins exactly as the last release that shipped them had them. Frozen:
# app.core.builtin_subagents recognises these texts by their fingerprints, so
# they must not follow later edits to the starter-team template.
LEGACY_AGENTS = json.loads(
    (Path(__file__).parent / "fixtures" / "legacy_builtin_agents.json").read_text(encoding="utf-8"))
LEGACY_GENERAL_PURPOSE_PROMPT = next(a["prompt"] for a in LEGACY_AGENTS if a["id"] == "general-purpose")


def create_unchanged_builtin(agent_id):
    definition = next((row for row in LEGACY_AGENTS if row["id"] == agent_id), None)
    if definition is None:  # Explore and Plan retain their prior unconditional retirement.
        return database.create_profile(agent_id, agent_id, None, {}, is_builtin=True)
    database.create_subagent(
        subagent_id=agent_id, name=definition["name"], description=definition["description"],
        prompt=definition["prompt"], tools=definition["tools"], model=definition["model"],
        is_builtin=True,
    )
    return database.get_profile(agent_id)

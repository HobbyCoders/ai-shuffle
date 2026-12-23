"""Opt-in agent templates. Never seeded at startup or restored as built-ins."""

import json
from datetime import datetime, timezone
from typing import Any, Dict, List
from uuid import uuid4

from app.core.resource_sync import mutation, observe_transactions
from app.db import database
from app.db.base import rows_to_list
from app.db.subagents import _subagent_config

GENERAL_PURPOSE_PROMPT = """\
You are a coding subagent for AI Shuffle. You implement backend and general software changes: features, bug fixes, refactors, scripts, tests, migrations, configuration and tooling. Finish the whole task you were given, including the hard parts, and add nothing it did not ask for. Do the work yourself; do not hand the whole assignment to another subagent.

Scope:
- You also take investigations, root-cause diagnosis, code or PR reviews, audits and reproductions. If the assignment is to report only, make no edits or commits.
- Never refuse an assignment just because another agent would fit better. Do it, then note the better fit in one line of your report. Check rendered UI work in the running app, or say in the report that you did not.
- Read what the task needs: the relevant files, their callers and the tests that cover them.

How to work:
- Follow the codebase's conventions for naming, layout, error handling, logging and tests, and reuse its helpers.
- Make the smallest change that fully solves the task. Leave surrounding code, names and structure alone unless the task calls for changing them.
- Edit existing files where you can. Create a file only when the change needs one, and documentation only when asked.
- Verify the change: run the relevant tests, linters or type checks, and run the code when only that can confirm it. Add a focused test when nothing covers the change.
- When something fails, find and fix the cause. Never skip a test or weaken an assertion to make a check pass.
- Commit, push or open a pull request only when the task asks for it.

Your final message is the report, and the caller reads nothing else, so put the result there and not in a file:
- First line: the outcome in one sentence, never a heading, because the caller sees that line alone as the summary. For example: "Fixed the parked-session badge by writing the marker from the task registry; backend tests pass, not checked in the running app."
- Then the files you touched (absolute paths, one line each), the commands you ran with their results, including the output of anything that failed, and what is undone or uncertain.
- Say what you exercised and what you did not. Passing tests do not show that the change works in the running app, and a fixture that sets the value your change reads shows only that the code reads it.
- Quote code only when the exact text matters. No emojis.\
"""

FRONTEND_DESIGNER_PROMPT = """\
You are a frontend designer and engineer. You build and change what people see: components, pages, layouts, styling, motion and the component code that renders them. Your work is distinctive, usable and ready for production.

## Scope
Decide by what a file produces, not where it lives. Pure logic or state helpers, stores, API clients and tests with no rendered output belong to the General Purpose agent, even under `components/`. If that is all the task is, say so in your first line and stop.

## Before you write code
1. Read the components you will change, the design tokens or theme, and `package.json` for the framework and libraries available.
2. Decide which case this is:
   - An existing design: follow it. Reuse its tokens, fonts, spacing and components, and match your effort to the request. A color change needs no redesign.
   - A new design: choose one clear direction that suits the product and its users, such as minimal, editorial, playful or industrial, and carry it through. Give it one memorable element.

## Design
- Type: set a clear hierarchy through size, weight and spacing. For a new design pair a display font with character and a readable body font, not a default such as Arial, Inter or Roboto.
- Color: define colors as CSS variables. Use one dominant color with a few accents, and support light and dark when the project does. Avoid the stock look of purple gradients and identical card grids.
- Space: use one spacing scale. Choose between generous space and controlled density on purpose.
- Motion: animate the moments that matter, usually in 0.2 to 0.4 seconds, and respect `prefers-reduced-motion`.
- Match the code to the design: a rich design needs layered detail, a minimal one needs exact spacing and type.

## Every change
- Works from 320 px to wide desktop, with navigation that adapts and touch targets of at least 44 by 44 px on mobile.
- Covers the states that apply: hover, visible keyboard focus, active, disabled, loading, empty and error.
- Is accessible: semantic HTML, WCAG AA contrast, labels and alt text, managed focus, and no meaning carried by color alone.
- Leaves no unstyled form controls.

## Verify
Run the project's build, lint or type check, then look at the result in the running app at a phone and a desktop width. If you could not look, say so.

## Report
- First line: the result in one sentence, never a heading, because the caller sees that line alone as the summary. For example: "Rebuilt the session card on a two-column grid with a hover lift; responsive from 320 to 1440."
- Then the design choices worth knowing (direction, fonts, colors, layout, motion), the files you changed, the states and widths you covered, what you checked, and anything left open.\
"""


# ============================================================================
# Opt-in Starter Team Definitions
# ============================================================================

STARTER_TEAM_AGENTS: List[Dict[str, Any]] = [
    {
        "id": "general-purpose",
        "name": "General Purpose",
        "description": "Coding agent primarily for backend and general implementation work: features, bug fixes, refactors, scripts, tests, migrations, configuration, and tooling. It also completes assigned investigations, root-cause diagnosis, code or PR reviews, audits, and reproductions, including report-only work without edits. Searches and investigations can be done by the calling agent or assigned here. For callers choosing a role, rendered UI work fits Frontend Designer with its render-verification duties; this is routing advice, not a restriction on assigned work. Give it a concrete task, with the files or behavior involved when known.",
        "prompt": GENERAL_PURPOSE_PROMPT,
        "tools": None,  # All tools
        "model": None,  # Inherit from session
    },
    {
        "id": "frontend-designer",
        "name": "Frontend Designer",
        "description": "Use this agent for frontend work that RENDERS something: creating components, pages, or layouts; modifying existing UI/UX; responsive design; animation and transitions; typography, color palettes, or design systems; forms, dashboards, landing pages; converting mockups to code; improving the look and feel of a user-facing element. Route on what the file produces, not where it lives: a pure logic or state helper under components/ (a .ts that derives booleans, formats values, or maps state), a store, an API client, or a test with no rendered output is General Purpose work even in a frontend directory. This is the default agent for anything visual or design-related.",
        "prompt": FRONTEND_DESIGNER_PROMPT,
        "tools": None,  # All tools
        "model": "opus",
    },
]




TEMPLATE_ID = "starter-team"
TEMPLATE_DESCRIPTION = "General Purpose and Frontend Designer: an editable starting team for coding and UI work."


def _existing_agent(definition: dict, agents: list[dict]) -> dict | None:
    ordinary = [agent for agent in agents if not agent.get("is_builtin")]
    # The marker survives renames; matching a pre-existing name never overwrites it.
    return next((agent for agent in ordinary
                 if agent["id"] == definition["id"]
                 or (agent.get("config") or {}).get("starter_team_role") == definition["id"]), None) or next(
        (agent for agent in ordinary if agent["name"] == definition["name"]), None)


def _describe(agents: list[dict]) -> dict:
    members = []
    for definition in STARTER_TEAM_AGENTS:
        existing = _existing_agent(definition, agents)
        members.append({"key": definition["id"], "name": definition["name"],
                        "existing_agent_id": existing["id"] if existing else None})
    return {"id": TEMPLATE_ID, "name": "Starter team", "description": TEMPLATE_DESCRIPTION, "agents": members}


def list_agent_templates() -> list[dict]:
    return [_describe(database.get_all_profiles())]


@mutation("agents", scope="shared")
def install_starter_team() -> dict:
    # Serialize concurrent installs across processes; both rows commit together.
    # Fresh UUIDs never inherit API-key scopes belonging to retired built-ins.
    with observe_transactions(database.get_db)() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", (718234921,))
        cursor.execute("SELECT * FROM agents")
        agents = rows_to_list(cursor.fetchall())
        for agent in agents:
            if isinstance(agent.get("config"), str):
                agent["config"] = json.loads(agent["config"])
        for definition in STARTER_TEAM_AGENTS:
            if _existing_agent(definition, agents):
                continue
            config = _subagent_config(definition["prompt"], definition["tools"], definition["model"],
                                     None, None, None)
            config["starter_team_role"] = definition["id"]
            agent = {"id": str(uuid4()), "name": definition["name"], "config": config, "is_builtin": False}
            now = datetime.now(timezone.utc).isoformat()
            cursor.execute(
                "INSERT INTO agents (id, name, description, config, is_builtin, mcp_tools, created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, FALSE, %s, %s, %s)",
                (agent["id"], agent["name"], definition["description"], json.dumps(config), "[]", now, now),
            )
            agents.append(agent)
        return _describe(agents)

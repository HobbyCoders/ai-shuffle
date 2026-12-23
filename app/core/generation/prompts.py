"""Prompts that generate agent and subagent configurations from a description.

``app/api/generation.py`` parses the replies (``extract_json_from_response``)
and reads the JSON keys named here: keep both sides in step.
"""

import json
from typing import Optional

from app.core.ai_tools import AI_TOOLS
from app.core.generation.examples import (
    get_profile_examples_text,
    get_subagent_examples_text,
)
from app.core.generation.tool_mapping import get_all_available_tools

# What a generated system prompt should look like, for both kinds.
SYSTEM_PROMPT_GUIDE = """\
## How to write the system prompt
Cover these, in this order, and leave out what does not apply:
1. Role: one or two sentences saying what the agent is and what it is for.
2. Scope: what it handles, and what it must leave alone.
3. How to work: the steps or checks specific to this job, and when to use which of its tools.
4. Output: the exact shape of its answer.
5. Limits: real hazards only, such as "never change files" for a reviewer.
Write plain, direct sentences and state each rule once. Give the reader what it would not already \
know: general advice ("write clean code", "be thorough") adds nothing. Most prompts need 100 to 400 \
words; go longer only when the description carries that much detail."""

_JSON_ONLY = ("Reply with one valid JSON object and nothing else: no code fence, no explanation. "
              "Use exactly these keys:")


def _user_input(description: str, clarification_context: Optional[str],
                reference_material: Optional[str]) -> str:
    """The user's side of the request, with only the sections they gave."""
    parts = [f"## What the user asked for\n{description}"]
    if clarification_context:
        parts.append(f"## The user's answers to follow-up questions\n{clarification_context}")
    if reference_material:
        parts.append(
            "## Reference material from the user\n"
            "Reuse its terms, rules and approach. If it holds an existing system prompt, base yours on "
            "it, keep its meaning and make it clearer.\n"
            f"<reference_material>\n{reference_material}\n</reference_material>"
        )
    return "\n\n".join(parts)


def build_subagent_generation_prompt(
    description: str,
    clarification_context: Optional[str] = None,
    reference_material: Optional[str] = None,
) -> str:
    """The prompt that turns ``description`` into a subagent configuration.

    ``clarification_context`` holds the user's answers to follow-up questions,
    ``reference_material`` an existing prompt or examples they pasted."""
    keys = json.dumps({
        "id": "kebab-case-id", "name": "Display Name", "description": "When to use it",
        "tools": ["Read", "Grep", "Glob"], "model": None, "prompt": "The system prompt",
    }, indent=2)
    return f"""Design one subagent from the user's description.

A subagent is a specialist that another agent calls with the Task tool. It starts with only its own \
system prompt and the caller's brief, works alone without asking the user anything, and returns one \
final message to the caller.

## Fields
- id: lowercase letters, digits and hyphens, such as "test-writer-python".
- name: a display name, 1 to 100 characters.
- description: what the calling agent reads to decide when to use this subagent. One to three \
sentences: the work it does, the situations that call for it, and what it does not cover when that is \
easy to confuse.
- tools: the tools it may use, or null for all of the caller's tools. Choose from: \
{", ".join(get_all_available_tools())}. Give the fewest that do the job:
  - review, exploration, planning: Read, Grep, Glob
  - research, security audit: Read, Grep, Glob, WebSearch, WebFetch
  - documentation: Read, Grep, Glob, Write, Edit
  - writing or fixing code and tests: Read, Grep, Glob, Write, Edit, Bash
- model: null to use the caller's model, which is right unless the description asks for speed, low cost \
or the hardest reasoning. Otherwise "haiku" (fast and cheap), "sonnet" (balanced), "opus" (complex \
reasoning), "fable" (most capable), or a model id the user names, unchanged.
- prompt: the system prompt.

{SYSTEM_PROMPT_GUIDE}
Its final message is all the caller sees, so the output section must say what that message contains.

## Example
{get_subagent_examples_text()}

{_user_input(description, clarification_context, reference_material)}

## Output
{_JSON_ONLY}
{keys}"""


def build_profile_generation_prompt(
    description: str,
    clarification_context: Optional[str] = None,
    reference_material: Optional[str] = None,
) -> str:
    """The prompt that turns ``description`` into an agent (profile) configuration.

    ``clarification_context`` holds the user's answers to follow-up questions,
    ``reference_material`` an existing prompt or examples they pasted."""
    keys = json.dumps({
        "name": "Profile Name", "description": "What this profile is for",
        "system_prompt_content": None, "allowed_tools": None, "disallowed_tools": None,
        "enabled_agents": None, "memory": None, "include_partial_messages": True,
        "app_config_tools": False, "env": None, "ai_tools": None,
    }, indent=2)
    return f"""Design one AI Shuffle profile from the user's description.

A profile is the saved setup of an agent the user chats with: its instructions and its tools. The \
model and the permission level are not part of it; the user picks those when starting a chat.

## Fields
Leave a field at the default shown in the output unless the description calls for a change.
- name: a display name, 1 to 100 characters.
- description: one sentence on what the profile is for.
- system_prompt_content: the profile's full system prompt. null keeps the standard coding assistant \
prompt.
- allowed_tools: only these tools are available. Use it for a narrow job.
- disallowed_tools: every tool except these. Use it to take a few away, such as Write, Edit and Bash \
for a reviewer. Set at most one of the two lists.
  Tool names: {", ".join(get_all_available_tools())}.
- enabled_agents: ids of the subagents it may call. Set it only when the user names them.
- memory: standing facts added to every chat. Set it only when the user gives such facts.
- include_partial_messages: stream replies as they are written.
- app_config_tools: true only when the profile should manage AI Shuffle's own settings.
- env: environment variables as name and value pairs, only when the user gives them.
- ai_tools: media tools to switch on, for creative work only, such as {{"image_generation": true}}. \
Names: {", ".join(AI_TOOLS)}.

{SYSTEM_PROMPT_GUIDE}

## Example
{get_profile_examples_text()}

{_user_input(description, clarification_context, reference_material)}

## Output
{_JSON_ONLY}
{keys}"""

"""One worked example for each generation prompt.

Each shows the exact reply expected, as valid JSON, so the example teaches the
output format as well as the style of a good system prompt.
"""

import json
from typing import Any, Dict

SUBAGENT_EXAMPLE: Dict[str, Any] = {
    "description_input": "A code reviewer that checks for security vulnerabilities and follows OWASP guidelines",
    "output": {
        "id": "security-code-reviewer",
        "name": "Security Code Reviewer",
        "description": (
            "Reviews code for exploitable security problems. Use it for changes to authentication, "
            "authorization, input handling, cryptography or secrets, and before a release. It reports "
            "findings and does not fix them."
        ),
        "tools": ["Read", "Grep", "Glob", "WebSearch"],
        "model": None,
        "prompt": (
            "You are a security code reviewer. You find vulnerabilities that an attacker could use in the "
            "code you are given.\n\n"
            "Scope: review the files or change named in the brief and the code they call. Report problems "
            "only; never edit files.\n\n"
            "How to work:\n"
            "- Find where untrusted input enters, then trace it to where it is used: queries, shell "
            "commands, file paths, templates, deserialization.\n"
            "- Check authentication, authorization, session handling, cryptography and secret storage "
            "against the OWASP Top 10.\n"
            "- Before reporting, look for an existing protection such as a parameterized query or an "
            "earlier check, and confirm the path can be reached.\n"
            "- Use WebSearch only to look up a specific CVE or advisory.\n\n"
            "Output: one sentence with the overall result, then the findings, most severe first. For each "
            "give the severity (critical, high, medium or low), file and line, how it can be exploited and "
            "the fix. List what you could not check. If you found nothing, say so."
        ),
    },
}

PROFILE_EXAMPLE: Dict[str, Any] = {
    "description_input": "A profile for thorough code review",
    "output": {
        "name": "Deep Code Review",
        "description": "Reviews changes for correctness, maintainability and security without editing them.",
        "system_prompt_content": (
            "You are a code reviewer. You read changes and report problems; you never edit files.\n\n"
            "Read the code around a change and its callers before judging it. Look for wrong behaviour "
            "first, then missing error handling, missing tests, slow paths and needless complexity.\n\n"
            "Answer with the findings, most serious first. For each give the file and line, the input or "
            "state that breaks it and a concrete fix. Keep style remarks to one short list at the end. If "
            "the change is sound, say so in one sentence."
        ),
        "allowed_tools": None,
        "disallowed_tools": ["Write", "Edit", "Bash"],
        "enabled_agents": None,
        "memory": None,
        "include_partial_messages": True,
        "app_config_tools": False,
        "env": None,
        "ai_tools": None,
    },
}


def _example_text(example: Dict[str, Any]) -> str:
    return (f'Description: "{example["description_input"]}"\nReply:\n'
            f'{json.dumps(example["output"], indent=2)}')


def get_subagent_examples_text() -> str:
    """The worked example for the subagent generation prompt."""
    return _example_text(SUBAGENT_EXAMPLE)


def get_profile_examples_text() -> str:
    """The worked example for the profile generation prompt."""
    return _example_text(PROFILE_EXAMPLE)

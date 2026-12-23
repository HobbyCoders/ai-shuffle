"""The tool names the generation prompts offer.

Names are the ones the agent editor saves (``app.core.tool_access``): fluid's
built-in names, which the Claude Code leg translates, and one pattern for the
whole browser server.
"""

from typing import Dict, List

TOOL_CATEGORIES: Dict[str, List[str]] = {
    "files": ["Read", "Grep", "Glob", "Write", "Edit"],
    "execution": ["Bash", "Monitor"],
    "web": ["WebFetch", "WebSearch"],
    "delegation": ["Task"],
    "browser": ["mcp__browser__*"],
}


def get_all_available_tools() -> List[str]:
    """Every tool name the prompts offer, by category."""
    return [name for names in TOOL_CATEGORIES.values() for name in names]

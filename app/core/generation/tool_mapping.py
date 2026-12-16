"""
Tool Mapping for AI Generation

Lists the tool names the generation prompts offer.
"""

from typing import Dict, List, Optional, Set

# ============================================================================
# Browser Tools (browser MCP)
# ============================================================================

# The browser MCP is AI Shuffle's own spawned STDIO server (server name
# ``browser``), replacing the previous "Claude in Chrome" integration. Tool
# names are namespaced under the server: ``mcp__browser__<tool>``. Only the
# core 4 tools ship today; tier-2 tools are added to this list as they land.
BROWSER_TOOLS: List[str] = [
    "mcp__browser__browser_navigate",
    "mcp__browser__browser_snapshot",
    "mcp__browser__browser_act",
    "mcp__browser__browser_screenshot",
    "mcp__browser__browser_watch",
    "mcp__browser__browser_read_text",
    "mcp__browser__browser_eval",
    "mcp__browser__browser_console",
    "mcp__browser__browser_network",
    "mcp__browser__browser_tabs",
    "mcp__browser__browser_resize",
    "mcp__browser__browser_upload",
    "mcp__browser__browser_batch",
    "mcp__browser__browser_record",
]

# ============================================================================
# Tool Categories
# ============================================================================

TOOL_CATEGORIES: Dict[str, Optional[List[str]]] = {
    "read_only": ["Read", "Grep", "Glob"],
    "file_ops": ["Read", "Write", "Edit", "Glob", "Grep"],
    "execution": ["Bash"],
    "web": ["WebFetch", "WebSearch"],
    "management": ["TaskCreate", "TaskGet", "TaskList", "TaskUpdate", "Agent"],
    "notebook": ["NotebookEdit"],
    "browser": BROWSER_TOOLS,
    "all": None,  # Special: inherit all tools
}

# ============================================================================
# Helper Functions
# ============================================================================

def get_all_available_tools() -> List[str]:
    """Get list of all available tool names."""
    all_tools: Set[str] = set()
    for tools in TOOL_CATEGORIES.values():
        if tools:
            all_tools.update(tools)
    return sorted(list(all_tools))

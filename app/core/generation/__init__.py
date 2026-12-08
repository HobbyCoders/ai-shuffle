"""
AI Generation Module

Provides intelligent generation of agent and subagent configurations
with domain awareness, smart tool mapping, and interactive clarification.
"""

from app.core.generation.tool_mapping import (
    TOOL_CATEGORIES,
)

from app.core.generation.templates import (
    DOMAIN_TEMPLATES,
)

from app.core.generation.examples import (
    SUBAGENT_EXAMPLES,
    PROFILE_EXAMPLES,
    get_subagent_examples_text,
    get_profile_examples_text,
)

from app.core.generation.prompts import (
    build_profile_generation_prompt,
    build_subagent_generation_prompt,
)

from app.core.generation.clarification import (
    analyze_description,
    get_clarification_questions,
    should_ask_clarification,
)

__all__ = [
    # Tool mapping
    "TOOL_CATEGORIES",
    # Templates
    "DOMAIN_TEMPLATES",
    # Examples
    "SUBAGENT_EXAMPLES",
    "PROFILE_EXAMPLES",
    "get_subagent_examples_text",
    "get_profile_examples_text",
    # Prompts
    "build_profile_generation_prompt",
    "build_subagent_generation_prompt",
    # Clarification
    "analyze_description",
    "get_clarification_questions",
    "should_ask_clarification",
]

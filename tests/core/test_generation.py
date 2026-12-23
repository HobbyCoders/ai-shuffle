"""
Tests for the AI generation module.

Tests the clarification logic and prompt building functionality.
"""

import json


class TestClarification:
    """Test the clarification logic."""

    def test_is_too_short_triggers_clarification(self):
        """Should trigger clarification for very short descriptions."""
        from app.core.generation.clarification import should_ask_clarification

        assert should_ask_clarification("a tool") is True
        assert should_ask_clarification("helper") is True

    def test_detailed_description_no_clarification(self):
        """Should not trigger clarification for detailed descriptions."""
        from app.core.generation.clarification import should_ask_clarification

        description = "A Python test writer that uses pytest and generates comprehensive unit tests with fixtures, mocks, and edge case coverage"
        assert should_ask_clarification(description) is False


    def test_get_clarification_questions(self):
        """Should return questions for unclear descriptions."""
        from app.core.generation.clarification import get_clarification_questions

        questions = get_clarification_questions("a tool")
        assert len(questions) > 0
        assert all(q.id for q in questions)
        assert all(q.question for q in questions)


def _reply_keys(prompt: str) -> set:
    """The keys of the JSON object the prompt's output section shows."""
    return set(json.loads(prompt[prompt.rindex("\n{") :]))


class TestPrompts:
    """The prompts and app/api/generation.py, which parses the replies."""

    def test_subagent_prompt_asks_for_the_fields_the_parser_reads(self):
        from app.api.generation import extract_json_from_response
        from app.core.generation.examples import get_subagent_examples_text
        from app.core.generation.prompts import build_subagent_generation_prompt

        prompt = build_subagent_generation_prompt("Finds slow queries", "On PostgreSQL", "Use EXPLAIN")
        keys = {"id", "name", "description", "tools", "model", "prompt"}
        assert _reply_keys(prompt) == keys
        assert "Finds slow queries" in prompt
        assert "On PostgreSQL" in prompt
        assert "<reference_material>\nUse EXPLAIN\n</reference_material>" in prompt
        # The example is a reply the parser accepts, whole.
        example = get_subagent_examples_text()
        assert example in prompt
        assert set(extract_json_from_response(example)) == keys

    def test_profile_prompt_asks_for_the_fields_the_parser_reads(self):
        from app.api.generation import extract_json_from_response
        from app.core.generation.examples import get_profile_examples_text
        from app.core.generation.prompts import build_profile_generation_prompt
        from app.core.models import AgentExportData

        prompt = build_profile_generation_prompt("A Python development profile")
        keys = _reply_keys(prompt)
        assert "A Python development profile" in prompt
        assert "<reference_material>" not in prompt
        assert keys <= set(AgentExportData.model_fields)
        example = extract_json_from_response(get_profile_examples_text())
        assert set(example) == keys
        AgentExportData(**example)

        # A chat picks its model and permission level, and the parser drops
        # both, so the prompt offers neither (bypass least of all: SEC-13).
        assert not keys & {"model", "permission_mode"}
        for retired in ("permission_mode", "bypassPermissions", "acceptEdits", "thinking_mode",
                        "system_prompt_preset", "system_prompt_append", "setting_sources",
                        "max_buffer_size", "enable_file_checkpointing"):
            assert retired not in prompt

    def test_offered_tools_are_names_the_harness_runs(self):
        """A retired name in a saved allow list grants nothing."""
        from app.core.generation.tool_mapping import TOOL_CATEGORIES, get_all_available_tools
        from fluid.context.plugin_import import NATIVE_TOOL_NAMES

        offered = set(get_all_available_tools())
        assert offered - NATIVE_TOOL_NAMES == set(TOOL_CATEGORIES["browser"])

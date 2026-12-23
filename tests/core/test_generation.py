"""
Tests for the AI generation module.

Tests the clarification logic and prompt building functionality.
"""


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


class TestPrompts:
    """Test the prompt building functions."""


    def test_build_profile_generation_prompt(self):
        """Should build comprehensive profile generation prompt."""
        from app.core.generation.prompts import build_profile_generation_prompt

        prompt = build_profile_generation_prompt("A Python development profile")

        # Should contain key sections
        assert "profile" in prompt.lower()
        assert "A Python development profile" in prompt
        assert "model" in prompt
        assert "permission_mode" in prompt
        assert "system_prompt_content" in prompt

        # Dead SDK-era fields must not be offered to the generator —
        # the fluid harness ignores them (ruling A12)
        assert "thinking_mode" not in prompt
        assert "system_prompt_preset" not in prompt
        assert "system_prompt_append" not in prompt
        assert "setting_sources" not in prompt
        assert "max_buffer_size" not in prompt
        assert "enable_file_checkpointing" not in prompt

        # Bypass is never recommended: a generated automation profile would
        # otherwise run every tool unguarded (SEC-13).
        assert "bypassPermissions" not in prompt

        # Should contain examples
        assert "Example" in prompt

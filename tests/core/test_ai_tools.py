"""
Unit tests for AI tools registry module.

Tests cover:
- AI_TOOLS dictionary structure and contents
- AIToolsConfig dynamic model generation
- Edge cases and validation
"""


# Import the module under test
from app.core.ai_tools import AI_TOOLS, AIToolsConfig


class TestAIToolsConfigModel:
    """Test the dynamically generated AIToolsConfig Pydantic model."""


    def test_aitools_config_instantiation_with_defaults(self):
        """Should be able to instantiate with all defaults."""
        config = AIToolsConfig()

        for tool_id in AI_TOOLS.keys():
            assert getattr(config, tool_id) is False

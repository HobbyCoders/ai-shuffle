"""Tests for the jq expression parser."""

import pytest
from app.core.jq_shim.parser import parse_jq_expression, NodeType, ParseError


class TestLiterals:
    """Test literal value parsing."""


    def test_parse_string_with_escapes(self):
        """Should parse string with escapes."""
        ast = parse_jq_expression('"hello\\nworld"')
        assert ast.type == NodeType.STRING
        assert ast.value == "hello\nworld"


class TestParentheses:
    """Test parenthesized expressions."""

    def test_parse_parenthesized(self):
        """Should parse parenthesized expression."""
        # Use a simple parenthesized expression (not arithmetic since we don't support +)
        ast = parse_jq_expression("(.a | .b)")
        # Should just return the inner expression
        assert ast is not None
        assert ast.type == NodeType.PIPE


class TestParseErrors:
    """Test parse error handling."""

    def test_error_unclosed_string(self):
        """Should error on unclosed string."""
        with pytest.raises(ParseError):
            parse_jq_expression('"unclosed')


    def test_error_invalid_char(self):
        """Should error on invalid character."""
        with pytest.raises(ParseError):
            parse_jq_expression("@invalid")

"""Tests for the jq expression evaluator."""

import pytest
from app.core.jq_shim.parser import parse_jq_expression
from app.core.jq_shim.evaluator import evaluate, EvaluationError, EMPTY


class TestBasicEvaluation:
    """Test basic evaluation functionality."""

    def test_identity(self):
        """Identity should return input unchanged."""
        ast = parse_jq_expression(".")
        assert evaluate(ast, {"a": 1}) == {"a": 1}


class TestFieldAccess:
    """Test field access evaluation."""

    def test_field_access(self):
        """Should access object fields."""
        ast = parse_jq_expression(".field")
        assert evaluate(ast, {"field": "value"}) == "value"


    def test_missing_field_returns_none(self):
        """Missing field should return None."""
        ast = parse_jq_expression(".missing")
        assert evaluate(ast, {"other": 1}) is None


class TestArrayIndexing:
    """Test array indexing evaluation."""

    def test_array_index(self):
        """Should index arrays."""
        ast = parse_jq_expression(".[1]")
        assert evaluate(ast, [1, 2, 3]) == 2

    def test_negative_index(self):
        """Should handle negative indices."""
        ast = parse_jq_expression(".[-1]")
        assert evaluate(ast, [1, 2, 3]) == 3


class TestIteration:
    """Test array/object iteration."""

    def test_array_iterate(self):
        """Should iterate over arrays."""
        ast = parse_jq_expression(".[]")
        assert evaluate(ast, [1, 2, 3]) == [1, 2, 3]

    def test_object_iterate(self):
        """Should iterate over object values."""
        ast = parse_jq_expression(".[]")
        result = evaluate(ast, {"a": 1, "b": 2})
        assert set(result) == {1, 2}

    def test_iterate_null(self):
        """Iterate on null should return empty list."""
        ast = parse_jq_expression(".[]")
        assert evaluate(ast, None) == []


class TestPipes:
    """Test pipe evaluation."""


    def test_pipe_with_iterate(self):
        """Should pipe through iteration."""
        ast = parse_jq_expression(".[] | .name")
        data = [{"name": "a"}, {"name": "b"}]
        assert evaluate(ast, data) == ["a", "b"]


class TestDefaults:
    """Test default value evaluation."""

    def test_default_value(self):
        """Should use default when field is null."""
        ast = parse_jq_expression('.missing // "default"')
        assert evaluate(ast, {}) == "default"


    def test_default_with_false(self):
        """False should trigger default."""
        ast = parse_jq_expression('.field // "default"')
        assert evaluate(ast, {"field": False}) == "default"


    def test_default_with_zero(self):
        """Zero should not trigger default."""
        ast = parse_jq_expression(".field // 999")
        assert evaluate(ast, {"field": 0}) == 0


class TestVariables:
    """Test variable substitution."""

    def test_variable_substitution(self):
        """Should substitute variables."""
        ast = parse_jq_expression("$name")
        assert evaluate(ast, {}, {"name": "value"}) == "value"

    def test_undefined_variable_error(self):
        """Should error on undefined variable."""
        ast = parse_jq_expression("$undefined")
        with pytest.raises(EvaluationError):
            evaluate(ast, {})


class TestObjectConstruction:
    """Test object construction evaluation."""

    def test_simple_object(self):
        """Should construct objects."""
        ast = parse_jq_expression("{a: .x, b: .y}")
        data = {"x": 1, "y": 2}
        assert evaluate(ast, data) == {"a": 1, "b": 2}


class TestStringInterpolation:
    """Test string interpolation evaluation."""

    def test_string_interpolation(self):
        """Should interpolate strings."""
        ast = parse_jq_expression(r'"Hello \(.name)!"')
        assert evaluate(ast, {"name": "World"}) == "Hello World!"


class TestComparisons:
    """Test comparison evaluation."""

    def test_equality_true(self):
        """Should evaluate equality to true."""
        ast = parse_jq_expression(".x == 1")
        assert evaluate(ast, {"x": 1}) is True


    def test_less_than(self):
        """Should evaluate less than."""
        ast = parse_jq_expression(".x < 10")
        assert evaluate(ast, {"x": 5}) is True
        assert evaluate(ast, {"x": 15}) is False


class TestLogicalOperators:
    """Test logical operator evaluation."""


    def test_and_false(self):
        """Should evaluate and to false."""
        ast = parse_jq_expression(".a and .b")
        assert evaluate(ast, {"a": True, "b": False}) is False


    def test_not(self):
        """Should evaluate not."""
        ast = parse_jq_expression("not .a")
        assert evaluate(ast, {"a": True}) is False
        assert evaluate(ast, {"a": False}) is True


class TestBuiltinFunctions:
    """Test built-in function evaluation."""

    def test_select_true(self):
        """select() should return data when predicate is true."""
        ast = parse_jq_expression("select(.x > 0)")
        assert evaluate(ast, {"x": 5}) == {"x": 5}

    def test_select_false(self):
        """select() should return EMPTY when predicate is false."""
        ast = parse_jq_expression("select(.x > 0)")
        assert evaluate(ast, {"x": -1}) is EMPTY

    def test_map(self):
        """map() should apply expression to each element."""
        ast = parse_jq_expression("map(.name)")
        data = [{"name": "a"}, {"name": "b"}]
        assert evaluate(ast, data) == ["a", "b"]


class TestRealWorldPatterns:
    """Test patterns found in actual Claude Code hooks."""


    def test_empty_default(self):
        """Pattern: jq -r '.field // empty'"""
        ast = parse_jq_expression(".field // empty")
        data = {}
        result = evaluate(ast, data)
        assert result is EMPTY

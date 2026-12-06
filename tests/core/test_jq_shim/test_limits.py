"""Resource-limit tests for the jq shim: runaway programs and deeply nested
input must fail fast with a clear error instead of hanging or crashing."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.core.jq_shim import evaluator, jq
from app.core.jq_shim.evaluator import LimitError
from app.core.jq_shim.parser import MAX_PARSE_DEPTH, ParseError, parse_jq_expression

PROJECT_ROOT = Path(__file__).parent.parent.parent.parent


def nested_list(depth: int) -> list:
    root: list = []
    current = root
    for _ in range(depth):
        child: list = []
        current.append(child)
        current = child
    return root


class TestStepAndTimeLimits:

    def test_step_limit_is_configurable(self, monkeypatch):
        monkeypatch.setattr(evaluator, "MAX_STEPS", 1_000)
        with pytest.raises(LimitError, match=r"step limit \(1000\)"):
            jq("[.[] | tostring]", list(range(10_000)))
        # Small programs stay well under it
        assert jq("[.[] | tostring]", [1, 2]) == ["1", "2"]


    def test_counters_reset_per_evaluation(self, monkeypatch):
        monkeypatch.setattr(evaluator, "MAX_STEPS", 50)
        for _ in range(5):
            assert jq("[.[] | . == 1]", [1, 2, 3]) == [True, False, False]

    def test_optional_does_not_swallow_limit(self, monkeypatch):
        monkeypatch.setattr(evaluator, "MAX_STEPS", 1_000)
        with pytest.raises(LimitError):
            jq("[recurse(.)]?", 1)
        with pytest.raises(LimitError):
            jq("[.[] | [recurse(.)]?]", [1])


class TestPathologicalProgramsAreRejected:
    """Unbounded generators are not implemented, so they fail at compile time."""


    @pytest.mark.parametrize(
        "program",
        ["def f: f; f", "reduce range(1e9) as $x (0; .)", "[.[] as $x | $x]"],
    )
    def test_unsupported_syntax(self, program):
        with pytest.raises(ParseError, match="unsupported jq syntax"):
            parse_jq_expression(program)


class TestNestingLimits:

    def test_deep_array_construction(self):
        depth = MAX_PARSE_DEPTH + 5
        with pytest.raises(ParseError, match="nested too deeply"):
            parse_jq_expression("[" * depth + "]" * depth)

    def test_nesting_just_under_limit_parses(self):
        depth = MAX_PARSE_DEPTH - 2
        assert jq("[" * depth + "1" + "]" * depth, None) == json.loads(
            "[" * depth + "1" + "]" * depth
        )


    @pytest.mark.parametrize(
        "program", ["walk(.)", ". == .", "sort", "flatten", "[.] | unique"]
    )
    def test_deeply_nested_input(self, program):
        with pytest.raises(LimitError, match="nested too deeply"):
            jq(program, nested_list(5000))

    def test_iterative_builtins_handle_deep_input(self):
        # .. and recurse are iterative, so depth alone is not an error
        assert jq("[..] | length", nested_list(5000)) == 5001


def _run_cli(*args, input_data=""):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["JQ_SHIM_NO_FALLBACK"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "app.core.jq_shim", *args],
        input=input_data,
        capture_output=True,
        text=True,
        cwd=str(PROJECT_ROOT),
        env=env,
        timeout=120,
    )


class TestCliLimits:
    def test_deeply_nested_input_is_a_clean_error(self):
        result = _run_cli(".", input_data="[" * 100_000 + "]" * 100_000)
        assert result.returncode == 2
        assert "nested too deeply" in result.stderr
        assert "Traceback" not in result.stderr


    def test_unsupported_generator_without_fallback(self):
        result = _run_cli("-n", "[range(1e7)]")
        assert result.returncode == 3
        assert "range/1 is not defined" in result.stderr

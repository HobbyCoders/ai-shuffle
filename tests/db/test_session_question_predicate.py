"""Keep the linear predicate equivalent to the original, on tractable inputs."""
import re
from random import Random

import pytest

from app.db import session_questions as questions

_OLD_LIST = re.compile(r"(?:\r?\n[ \t]*(?:[-*+]|\d+[.)])[ \t]+[^\n]*)+[ \t\r\n]*$")
_OLD_SPACE = "\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"


def old_asks_question(content):
    prose = re.sub(r"`[^`]*`", "", content)
    prose = re.sub(r"\]\([^\)" + _OLD_SPACE + r"]*\)", "]", prose)
    prose = re.sub(r"<https?://[^>" + _OLD_SPACE + r"]*>", "", prose)
    prose = re.sub(r"(?<![a-zA-Z0-9_])https?://[^" + _OLD_SPACE + r"]*[^" + _OLD_SPACE + r".,;:!?)\]'\"]", "", prose)
    return re.search(r"\?[\"'’”)*_\]" + _OLD_SPACE + r"]*$", _OLD_LIST.sub("", prose)) is not None


def test_small_code_and_url_inputs_match_old_regexes():
    random = Random(679)
    tokens = ["`", "](", ")", "<https://", ">", "https://", "http://", "x", "?", "!", ".", "'", '"', "/", " ", "\t", "\n", "\ufeff", "\x1c", "é"]
    for _ in range(2000):
        content = "".join(random.choices(tokens, k=random.randrange(25)))
        assert questions.asks_question(content) == old_asks_question(content), repr(content)


@pytest.mark.parametrize(("content", "expected"), [
    ("Which?\r\n\t12)\titem\r\n+ \r\n", True),
    ("Which?\n-\t\n+  ", True),
    ("Which?\n- item\n\u00a0", False),
])
def test_raw_predicate_preserves_untrimmed_suffixes(content, expected):
    assert questions.asks_question(content) is expected
    assert questions.asks_question(content) == old_asks_question(content)


def test_no_bounded_tail_can_preserve_long_lists_and_code_spans():
    assert questions.asks_question("Which?\n" + "- item\n" * 2000)
    assert not questions.asks_question("`" + "code\n" * 2000 + "?`")

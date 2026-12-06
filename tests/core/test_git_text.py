"""Commit / PR text sanitizing (audit P12).

A mid-sentence generation artifact once reached a merged commit body, where it
cannot be corrected without rewriting history. The sanitizer removes only what
cannot plausibly be prose; the must-NOT-touch cases below are the point of the
module, so they outnumber the removal cases on purpose.
"""


from app.core.git_text import (
    sanitize_commit_text,
    sanitize_pr_body,
    sanitize_pr_title,
)


# ─── things it must strip ────────────────────────────────────────────────────


def test_strips_a_lone_vim_write_line():
    text = "fix(api): tighten the retry window\n\nThe old bound was a guess.\n:wq"
    assert sanitize_commit_text(text) == (
        "fix(api): tighten the retry window\n\nThe old bound was a guess."
    )


def test_strips_literal_no_output_lines():
    text = "chore: bump deps\n\n(no output)\nEverything still builds."
    assert sanitize_commit_text(text) == "chore: bump deps\n\nEverything still builds."


def test_strips_an_unbalanced_trailing_code_fence():
    text = "fix: handle the empty case\n\nThe guard was missing.\n```"
    assert sanitize_commit_text(text) == (
        "fix: handle the empty case\n\nThe guard was missing."
    )


def test_strips_trailing_whitespace_and_edge_blank_lines():
    text = "\n\nsubject line   \n\nbody line\t\n\n\n"
    assert sanitize_commit_text(text) == "subject line\n\nbody line"


def test_collapses_a_repeated_identical_line():
    text = "subject\n\nThe cache was never invalidated.\nThe cache was never invalidated."
    assert sanitize_commit_text(text) == "subject\n\nThe cache was never invalidated."


# ─── things it must NOT touch ────────────────────────────────────────────────


def test_leaves_ordinary_prose_byte_for_byte():
    text = (
        "refactor(store): fold the replay cache into the loader\n"
        "\n"
        "Two callers built the same dict from the same rows, and they drifted:\n"
        "one skipped deleted nodes, the other did not. Folding them means the\n"
        "skip rule lives in one place.\n"
        "\n"
        "- loader owns the cache now\n"
        "- the second builder is gone"
    )
    assert sanitize_commit_text(text) == text


def test_leaves_the_word_output_alone():
    text = "fix: quiet the runner\n\nThe command produced no output, which the\nparser read as a failure. It is not (no output matters here)."
    assert sanitize_commit_text(text) == text


def test_leaves_a_vim_command_inside_a_code_block():
    text = "docs: add the editing recipe\n\n```sh\nvim config.toml\n:wq\n```\n\nThat is the whole flow."
    assert sanitize_commit_text(text) == text


def test_leaves_repeated_identical_lines_inside_a_code_block():
    """Two identical closing braces are ordinary code, not an artifact."""
    text = "fix: close the scope\n\n```c\nif (a) {\n  if (b) {\n    go();\n  }\n  }\n}\n}\n```"
    assert sanitize_commit_text(text) == text


def test_leaves_repeated_identical_indented_lines():
    """A four-space markdown code block repeats lines legitimately."""
    text = "subject\n\n    }\n    }\n\ntail"
    assert sanitize_commit_text(text) == text


def test_leaves_a_mid_text_unbalanced_fence_alone():
    """Guessing which fence is the stray one risks eating real content."""
    text = "subject\n\n```\ncode\n\nand then some trailing prose."
    assert sanitize_commit_text(text) == text


def test_leaves_non_adjacent_repeats():
    """Only an immediate repeat is an artifact; a refrain is prose."""
    text = "subject\n\nIt was slow.\nWe fixed the index.\nIt was slow.\nSo we cached it."
    assert sanitize_commit_text(text) == text


def test_never_empties_text_that_had_content():
    """An empty commit message fails the commit — worse than the artifact."""
    assert sanitize_commit_text("(no output)") == "(no output)"
    assert sanitize_commit_text(":wq") == ":wq"


# ─── PR title / body wrappers ────────────────────────────────────────────────


def test_pr_title_flattens_to_one_line():
    assert sanitize_pr_title("feat: add the thing\nand more") == (
        "feat: add the thing and more"
    )


def test_pr_body_keeps_multiline_structure():
    body = "## What\n\nFolds the two loaders.\n\n## Why\n\nThey drifted."
    assert sanitize_pr_body(body) == body


# ─── logging ─────────────────────────────────────────────────────────────────

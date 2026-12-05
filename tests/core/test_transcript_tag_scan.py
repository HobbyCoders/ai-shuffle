"""Literal transcript tags keep lazy-first-pair semantics without prefix retries."""

import random
import re

from app.core.jsonl_parser import (
    _extract_local_command_output, _extract_task_notification_field, _parse_slash_command,
)


def test_tag_consumers_match_legacy_on_bounded_grammar():
    rng = random.Random(911)
    tags = ("task-id", "tool-use-id", "status", "summary", "result", "local-command-stdout",
            "command-message", "command-name", "command-args")
    pieces = ["", "literal", "\n", "\r\n", "\t", " ", "<", ">", "</bad>"]
    pieces += [f"<{tag}>" for tag in tags] + [f"</{tag}>" for tag in tags]
    corpus = ["", "<command-name></command-name>"]
    for _ in range(10_000):
        tag = rng.choice(tags)
        inner = "".join(rng.choices(pieces, k=rng.randrange(6)))
        block = f"<{tag}>{inner}</{tag}>"
        corpus.append("".join(rng.choices([block, *pieces], k=rng.randrange(1, 8))))
    for text in corpus:
        expected = {}
        for field, tag in (("command_id", "command-message"), ("command_name", "command-name"),
                           ("command_args", "command-args")):
            match = re.search(rf"<{tag}>(.*?)</{tag}>", text, re.DOTALL)
            if match:
                expected[field] = match.group(1).strip()
        slash = expected if "command_name" in expected and text.strip().startswith("<command-") else None
        assert _parse_slash_command(text) == slash
        for tag in tags:
            match = re.search(rf"<{tag}>(.*?)</{tag}>", text, re.DOTALL)
            expected_field = match.group(1).strip() if match else None
            assert _extract_task_notification_field(text, tag) == expected_field
            if tag == "local-command-stdout":
                assert _extract_local_command_output(text) == expected_field

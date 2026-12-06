"""Snapshot-only usage records must not blank the persisted context size.

fluid's delegated leg reports a mid-turn context breakdown as a SECOND ``Usage``
event for the same node, with every token field left at 0 — the call's tokens
were already billed by the first event and counting them twice would inflate the
turn. The streaming paths in ``query_engine`` / ``query_background`` overwrite
``metadata["last_call_*"]`` from each usage record, so without a guard that
second event would pin the persisted context-window size at zero.

Both streaming sites and the background site call the same predicate, so
covering it here covers all three without a full SDK streaming harness (the
pattern ``test_query_engine_rate_limit`` uses).
"""

import pytest

from app.core.query_streaming import is_context_snapshot_only


SNAPSHOT = {"categories": [], "totalTokens": 128, "maxTokens": 200_000}


class TestIsContextSnapshotOnly:
    def test_true_for_breakdown_with_no_billing(self):
        usage = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "context_usage": SNAPSHOT,
        }
        assert is_context_snapshot_only(usage) is True


    @pytest.mark.parametrize(
        "key",
        [
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        ],
    )
    def test_false_when_any_token_field_is_billed(self, key):
        # A record that reports real billing IS the last call, breakdown or not.
        assert is_context_snapshot_only({key: 7, "context_usage": SNAPSHOT}) is False

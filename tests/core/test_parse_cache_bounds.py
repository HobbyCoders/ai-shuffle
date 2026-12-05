"""Byte-bounded parse caches + the negative JSONL memo (findings B5 and B9).

B5: ``_parse_cache`` / ``_store_parse_cache`` used to hold up to 50 whole
transcripts EACH, serialized as JSON strings — unbounded in bytes (a transcript
carries inline base64 screenshots and untruncated tool inputs), and a cache HIT
still ``json.loads``-ed the entire transcript per request. They are now
:class:`~app.core.jsonl_parser.ByteBoundedLRU`s holding the transformed message
list itself.

B9: ``get_session_jsonl_path`` falls back to stat-ing every Claude project
directory. Sessions whose transcript lives only in Postgres hit that fallback on
every open/poll, so a miss is memoized for a short TTL.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from unittest.mock import patch

from app.core import jsonl_parser as jp
from app.core.jsonl_parser import ByteBoundedLRU, estimate_size
from tests.core.jsonl_cache_helpers import sdk_entries, setup_function, teardown_function  # noqa: F401  (module hooks)


# ---------------------------------------------------------------------------
# ByteBoundedLRU
# ---------------------------------------------------------------------------


def test_evicts_on_byte_budget_not_just_count():
    """The bug this class exists for: 50 entries is not a memory bound when one
    entry can be tens of megabytes."""
    payload = "x" * 100_000
    budget = estimate_size(payload) * 3
    cache = ByteBoundedLRU(max_entries=50, max_bytes=budget)

    for i in range(10):
        cache[f"k{i}"] = payload

    assert len(cache) <= 3
    assert cache.current_bytes <= budget
    # The most recent survives; the oldest are gone.
    assert "k9" in cache
    assert "k0" not in cache


def test_oversized_entry_is_not_cached_at_all():
    """A single screenshot-heavy transcript must not evict every other session
    on insert and then be evicted itself before it is ever read back."""
    cache = ByteBoundedLRU(max_entries=10, max_bytes=10**6, max_entry_bytes=1000)
    cache["small"] = "s"
    assert cache.put("huge", "y" * 100_000) is False

    assert "huge" not in cache
    assert "small" in cache, "an oversized insert evicted an unrelated entry"


def test_oversized_overwrite_drops_the_previous_value():
    """Refusing the new value must not leave the STALE one behind — a cache
    that keeps serving a superseded transcript is worse than a cache miss."""
    cache = ByteBoundedLRU(max_entries=10, max_bytes=10**6, max_entry_bytes=1000)
    cache["k"] = "old"
    assert cache.put("k", "y" * 100_000) is False
    assert "k" not in cache


# ---------------------------------------------------------------------------
# The store parse cache: a hit deserializes nothing and cannot be poisoned
# ---------------------------------------------------------------------------

def _loader(entries):
    calls = {"n": 0}

    def load(_sid, subpath=None):
        if subpath is not None:
            return []
        calls["n"] += 1
        return entries

    return load, calls


def test_mutating_a_returned_message_does_not_poison_the_cache():
    sid = "cache-poison-1"
    loader, _ = _loader(sdk_entries([("Q", "A")]))
    version = lambda _s: (2, 2)  # noqa: E731

    served, _ = jp.parse_session_history_from_store(
        sid, "/workspace", loader, store_version_loader=version
    )
    served[0]["content"] = "MUTATED"
    served[0]["injected"] = True

    again, _ = jp.parse_session_history_from_store(
        sid, "/workspace", loader, store_version_loader=version
    )
    assert again[0]["content"] != "MUTATED"
    assert "injected" not in again[0]


# ---------------------------------------------------------------------------
# B9 — negative memo for "no local JSONL"
# ---------------------------------------------------------------------------


def test_memo_is_dropped_when_the_session_cache_is_invalidated():
    """A transcript that appears on disk must become visible — invalidation is
    the signal that a session's history changed."""
    with tempfile.TemporaryDirectory() as tmpdir:
        projects_dir = Path(tmpdir) / "projects"
        project_dir = projects_dir / "-workspace"
        project_dir.mkdir(parents=True)
        sid = "appears-later"

        with patch("app.core.jsonl_parser.settings") as mock_settings:
            mock_settings.get_claude_projects_dir = projects_dir

            assert jp.get_session_jsonl_path(sid, "/workspace") is None

            jsonl = project_dir / f"{sid}.jsonl"
            jsonl.write_text('{"test": true}')
            assert jp.get_session_jsonl_path(sid, "/workspace") is None  # memoized

            jp.invalidate_parse_cache(sid)
            assert jp.get_session_jsonl_path(sid, "/workspace") == jsonl

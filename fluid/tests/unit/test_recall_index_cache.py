"""A bounded per-text cache changes CPU work, never lexical scores."""
import pytest
from fluid.codemode import relevance as matcher
from fluid.codemode.skills import SkillStore


@pytest.fixture(autouse=True)
def empty_index():
    matcher._recall_index.cache_clear()
    yield
    matcher._recall_index.cache_clear()


@pytest.mark.parametrize("query,expected,neighbor", [
    ("می‌خواهم", "من می‌خواهم کتاب بخوانم.", "او می‌رود به خانه"),
    ("ශ්‍රී", "ශ්‍රී ලංකා.", "ශ් රී are separate fixture fragments."),
])
def test_join_controls_stay_inside_words_without_prefix_neighbors(tmp_path, query, expected, neighbor):
    store = SkillStore(tmp_path)
    wanted = store.save_memory(expected)
    store.save_memory(neighbor)
    assert matcher.recall_terms(query) == frozenset({query.casefold()})
    assert [entry.id for entry, _ in store.search_memories(query)] == [wanted.id]

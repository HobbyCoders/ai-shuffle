"""Recall precision, scope, short-keyword and saved-skill ranking ratchets."""
from fluid.codemode.skills import SkillStore
from fluid.tools.builtins.recall import handler
from fluid.tools.registry import ToolCtx


def test_archived_scope_and_conflict_screens_still_apply(tmp_path):
    store = SkillStore(tmp_path)
    archived = store.save_memory("Purple theme uses accessible contrast.", scope="project:one")
    store.retire_memory(archived.id, reason="fixture")
    store.save_memory("Purple theme belongs to another project.", scope="project:two")
    hits = store.search_memories("purple theme", project="project:one")
    assert [(e.id, old) for e, old in hits] == [(archived.id, True)]


async def test_skill_results_rank_before_limit_and_do_not_match_build_for_ui(tmp_path):
    store = SkillStore(tmp_path)
    for name, description in (("build", "Build a binary"), ("theme", "Theme palette"),
                              ("ui_theme", "UI theme colors")):
        store.save(name, f'"""{description}."""\ndef helper():\n    return 1\n')
    # Drive persistence and index production, not a pre-ranked fake skill list.
    reopened = SkillStore(tmp_path)
    ctx = ToolCtx(extra={"recall_store": reopened})
    result = await handler({"query": "UI theme colors", "limit": 1}, ctx)
    assert "- ui_theme:" in result.text
    assert "- build:" not in result.text and "- theme:" not in result.text
    result = await handler({"query": "UI", "limit": 3}, ctx)
    assert "- build:" not in result.text

"""The ``# Memory`` rendering is ranked once and reused only while nothing it is
made from has changed: a corrected or forgotten fact is never sent again."""

import subprocess
import sys
from pathlib import Path

import pytest

from fluid.codemode import skills
from fluid.codemode.skills import SkillStore

PROJECT = "project:one"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(skills, "_rendered", type(skills._rendered)())
    store = SkillStore(tmp_path)
    store.save_memory("Deploys go through the blue pipeline.", when="When deploying the service")
    return store


@pytest.fixture
def ranked(monkeypatch):
    calls, real = [], SkillStore.memory_snapshot_plan
    monkeypatch.setattr(SkillStore, "memory_snapshot_plan",
                        lambda self, *args, **kwargs: (calls.append(1), real(self, *args, **kwargs))[1])
    return calls


def fresh(store, *args, **kwargs):
    """What a rendering that reuses nothing says now."""
    return store._render_memory(*args, **{"checkout": None, "task_query": "", "model": None, **kwargs})[0]


def test_unchanged_facts_are_ranked_once(store, ranked):
    first = store.render_memory_section(PROJECT, task_query="deploy the service")
    # A new store object per turn, and a task with the same content words.
    plan = {}
    again = SkillStore(store.root).render_memory_section(
        PROJECT, task_query="please, the service: deploy it", plan_out=plan)
    assert again == first and len(ranked) == 1
    assert any("When deploying" in line for line in plan["eligible_lines"])
    # The caller owns what it was given.
    plan["eligible_lines"].clear()
    other = {}
    store.render_memory_section(PROJECT, task_query="deploy the service", plan_out=other)
    assert other["eligible_lines"] and len(ranked) == 1


def test_a_just_in_time_delivery_does_not_rank_again(store, ranked):
    store.render_memory_section(PROJECT)
    store._facts.record_deliveries([{"at": 1.0, "fact": store.memories()[0].id, "session": "s"}])
    store.render_memory_section(PROJECT)
    assert len(ranked) == 1


@pytest.mark.parametrize("change", ["save", "correct", "forget", "retire", "recall", "other process"])
def test_every_change_is_in_the_next_rendering(store, change):
    fact = store.memories()[0]
    before = store.render_memory_section(PROJECT)
    assert fact.id in before
    if change == "save":
        store.save_memory("Second fact.", when="When testing the second fact")
    elif change == "correct":
        store.save_memory("Deploys go through the green pipeline.", fact.id,
                          when="When shipping", expected_revision=fact.revision)
    elif change == "forget":
        store.delete_memory(fact.id, explicit=True)
    elif change == "retire":
        store.retire_memory(fact.id, reason="stale")
    elif change == "recall":
        store.note_memories_recalled([fact.id])
    else:
        subprocess.run([sys.executable, "-c", (
            "import sys; from fluid.codemode.skills import SkillStore; "
            "SkillStore(sys.argv[1]).delete_memory(sys.argv[2], explicit=True)"
        ), str(store.root), fact.id], check=True, cwd=Path(skills.__file__).parents[2])
    after = store.render_memory_section(PROJECT)
    assert after == fresh(store, PROJECT)
    if change in ("forget", "retire", "other process"):
        assert fact.id not in after
    elif change == "correct":
        assert "When shipping" in after and "When deploying" not in after


def test_a_write_during_the_render_is_not_hidden(store, monkeypatch):
    """The stamp is read first, so a rendering is never filed under a newer one."""
    fact = store.memories()[0]
    real = SkillStore._render_memory

    def render(self, *args):
        result = real(self, *args)
        monkeypatch.setattr(SkillStore, "_render_memory", real)
        store.delete_memory(fact.id, explicit=True)
        return result

    monkeypatch.setattr(SkillStore, "_render_memory", render)
    assert fact.id in store.render_memory_section(PROJECT)
    assert fact.id not in store.render_memory_section(PROJECT)


def test_an_expired_fact_leaves_without_any_write(store, monkeypatch):
    fact = store.memories()[0]
    assert fact.id in store.render_memory_section(PROJECT)
    monkeypatch.setattr(skills.time, "time", lambda now=fact.expires_at + 1: now)
    after = store.render_memory_section(PROJECT)
    assert fact.id not in after and after == fresh(store, PROJECT)


def test_each_project_checkout_task_model_and_owner_has_its_own(store, tmp_path):
    store.save_memory("Only here.", scope=PROJECT, when="When working on project one")
    store.save_memory("feat/x has a .venv created", provenance="session", when="When running feat x tests")
    store.save_memory("Be brief.", key="behavior.claude.brief", protected=True)
    other = SkillStore(tmp_path / "other", owner="api:1")
    for _ in range(2):  # the second round reuses
        for args, kwargs in (((PROJECT,), {}), (("project:two",), {}),
                             ((PROJECT,), {"checkout": "/work/feat-x"}), ((PROJECT,), {"checkout": "/work/feat-y"}),
                             ((PROJECT,), {"model": "claude-opus-4-1"}), ((PROJECT,), {"model": "gpt-6"}),
                             ((PROJECT,), {"task_query": "running tests on feat"})):
            assert store.render_memory_section(*args, **kwargs) == fresh(store, *args, **kwargs)
        assert "When deploying" not in other.render_memory_section(PROJECT)


def test_the_kept_renderings_are_bounded(store):
    for index in range(skills.RENDERED_MEMORY_MAX + 5):
        store.render_memory_section(f"project:{index}")
    assert len(skills._rendered) == skills.RENDERED_MEMORY_MAX

"""Session intent transitions and standalone persistence; no provider or database."""
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from fluid.tools.builtins import plan, note, recall, register_builtins
from fluid.tools.registry import ToolCtx, ToolRegistry


def start(**overrides):
    return {"action": "update", "request_id": "start", "expected_revision": 0,
            "goal": "Ship the requested fix", "done_when": "Targeted checks pass",
            "tasks": [{"id": "a", "title": "Implement", "status": "pending"},
                      {"id": "b", "title": "Check", "status": "pending", "depends_on": ["a"]}], **overrides}


def test_atomic_updates_revisions_retries_and_no_mutation_on_error():
    original = plan.empty_plan()
    document, receipts, result, changed = plan.apply_update(original, [], start())
    assert changed and document["revision"] == 1 and original["tasks"] == []
    assert "plan" not in result and result["status_source"] == "model_reported"
    replay = plan.apply_update(document, receipts, start())
    assert replay[2]["replayed"] and not replay[3]
    before = deepcopy(document)
    for args, error in ((start(goal="changed"), "request_id"),
                        (start(request_id="stale"), "Revision conflict")):
        with pytest.raises(ValueError, match=error):
            plan.apply_update(document, receipts, args)
        assert document == before


@pytest.mark.parametrize("tasks,match", [
    ([{"id": "a", "title": "x", "status": "bogus"}], "status"),
    ([{"id": "a", "title": "x", "status": "blocked"}], "blocked_reason"),
    ([{"id": "a", "title": "x", "status": "pending", "depends_on": ["missing"]}], "Unknown task dependency"),
    ([{"id": "a", "title": "x", "status": "pending", "depends_on": ["b"]},
      {"id": "b", "title": "y", "status": "pending", "depends_on": ["a"]}], "cycle"),
    ([{"id": "a", "title": "x", "status": "cancelled"},
      {"id": "b", "title": "y", "status": "completed", "depends_on": ["a"]}], "cancellation is not success"),
    ([{"id": "a", "title": "x" * 121, "status": "pending"}], "title"),
    ([{"id": "a", "title": "x", "status": "pending", "references": [str(i) for i in range(4)]}], "references"),
    ([{"id": "a", "title": "x", "status": "pending", "evidence": ["x" * 201]}], "evidence"),
    ([{"id": "a", "title": "x", "status": "pending", "evidence": ["one", "two", "three"]}], "evidence"),
    ([{"id": "a", "title": "x", "status": "blocked", "blocked_reason": "x" * 201}], "blocked_reason"),
    ([{"id": "a", "title": "x", "status": "pending"}] * 2, "unique"),
    ([{"id": str(i), "title": "x", "status": "pending"} for i in range(51)], "50"),
])
def test_invalid_batch_rejected_whole(tasks, match):
    with pytest.raises(ValueError, match=match):
        plan.apply_update(plan.empty_plan(), [], start(tasks=tasks))


def test_payload_bound_and_receipt_window():
    with pytest.raises(ValueError, match="16KiB; send only changed tasks"):
        plan.apply_update(plan.empty_plan(), [], start(goal="x" * 17000))
    with pytest.raises(ValueError, match="goal"):
        plan.apply_update(plan.empty_plan(), [], start(goal="x" * 301))
    with pytest.raises(ValueError, match="done_when"):
        plan.apply_update(plan.empty_plan(), [], start(done_when="x" * 401))
    document, receipts, _, _ = plan.apply_update(plan.empty_plan(), [], start())
    for revision in range(1, 70):
        document, receipts, _, _ = plan.apply_update(document, receipts, {
            "action": "update", "expected_revision": revision, "request_id": str(revision)})
    assert len(receipts) == plan.MAX_RECEIPTS
    with pytest.raises(ValueError, match="Revision conflict"):
        plan.apply_update(document, receipts, start())


def test_plans_saved_under_older_larger_bounds_stay_updatable():
    # Text a plan stored before the tighter bounds is kept as-is when a later
    # update does not resend it, and an oversized plan can still be finished.
    long = "e" * 450
    legacy = {**plan.empty_plan(), "revision": 3, "goal": "g" * 550, "done_when": "d" * 900, "tasks": [
        {"id": f"t{i}", "title": "t" * 180, "status": "blocked" if i == 0 else "in_progress",
         "blocked_reason": "r" * 450 if i == 0 else None, "depends_on": [],
         "evidence": [long, long, long], "references": ["ref"] * 5} for i in range(12)]}
    for task in legacy["tasks"]:
        if task["blocked_reason"] is None:
            del task["blocked_reason"]
    assert len(json.dumps(legacy).encode()) > plan.MAX_PAYLOAD
    # Text sent now must fit the new bounds (the MCP schema enforces them
    # first). A status-only update omits title and keeps the stored text.
    status_only = [{"id": t["id"], "status": "completed"} for t in legacy["tasks"][1:]]
    document, _, _, _ = plan.apply_update(legacy, [], {
        "action": "update", "request_id": "finish", "expected_revision": 3, "tasks": status_only})
    kept = {t["id"]: t for t in document["tasks"]}
    assert kept["t1"]["evidence"] == [long, long, long] and kept["t1"]["references"] == ["ref"] * 5
    assert kept["t0"]["blocked_reason"] == "r" * 450 and document["goal"] == "g" * 550
    assert kept["t1"]["title"] == "t" * 180 and kept["t1"]["status"] == "completed"
    # A new task still needs a title.
    with pytest.raises(ValueError, match="title"):
        plan.apply_update(document, [], {"action": "update", "request_id": "new", "expected_revision": 4,
                                         "tasks": [{"id": "fresh", "status": "pending"}]})
    for change in ({"evidence": [long]}, {"title": "t" * 180}):
        with pytest.raises(ValueError, match="evidence|title"):
            plan.apply_update(document, [], {"action": "update", "request_id": "resend", "expected_revision": 4,
                                             "tasks": [{"id": "t1", "title": "x", "status": "completed", **change}]})
    # A new generation carries no old text, so rollover gets the current 16KiB bound.
    done = [{"id": "t0", "title": "Short title", "status": "cancelled"}]
    finished, _, _, _ = plan.apply_update(document, [], {
        "action": "update", "request_id": "cancel", "expected_revision": 4, "tasks": done})
    assert len(json.dumps(finished).encode()) > plan.MAX_PAYLOAD
    big = [{"id": f"r{i}", "title": "x" * 120, "status": "pending", "evidence": ["y" * 200]} for i in range(40)]
    with pytest.raises(ValueError, match="Stored plan exceeds 16KiB"):
        plan.apply_update(finished, [], {"action": "update", "request_id": "roll", "expected_revision": 5,
                                         "rollover": True, "goal": "g", "done_when": "d", "tasks": big})
    # A plan under the bound may not grow past it.
    small, receipts, _, _ = plan.apply_update(plan.empty_plan(), [], start())
    grow = [{"id": f"n{i}", "title": "x" * 120, "status": "pending", "evidence": ["y" * 200, "z" * 200]}
            for i in range(30)]
    for n, batch in enumerate((grow[:15], grow[15:])):
        try:
            small, receipts, _, _ = plan.apply_update(small, receipts, {
                "action": "update", "request_id": f"grow{n}", "expected_revision": small["revision"], "tasks": batch})
        except ValueError as exc:
            assert "Stored plan exceeds 16KiB" in str(exc)
            break
    else:
        raise AssertionError("a plan grew past 16KiB")


def test_rollover_cannot_hide_open_work_and_preserves_monotonic_revision():
    document, receipts, _, _ = plan.apply_update(plan.empty_plan(), [], start())
    rollover = start(expected_revision=1, request_id="next", rollover=True, goal="Second goal")
    with pytest.raises(ValueError, match="all tasks"):
        plan.apply_update(document, receipts, rollover)
    document, receipts, _, _ = plan.apply_update(document, receipts, start(
        expected_revision=1, request_id="finish", tasks=[
            {"id": "a", "title": "Implement", "status": "completed"},
            {"id": "b", "title": "Check", "status": "cancelled", "depends_on": []}]))
    updated, _, _, _ = plan.apply_update(document, receipts, {**rollover, "expected_revision": 2})
    assert updated["revision"] == 3 and updated["generation"] == 2
    assert updated["goal"] == "Second goal" and document["goal"] != updated["goal"]
    assert updated["tasks"][0]["status"] == "pending"


async def test_standalone_fresh_context_and_note_file_untouched(tmp_path):
    ctx = ToolCtx(cwd=str(tmp_path), session_id="s")
    ctx.extra["harness_state_root"] = str(tmp_path / "state")
    await note.handler({"action": "add", "text": "legacy scratch"}, ctx)
    notes = note.read_notes(ctx)
    registry = ToolRegistry()
    register_builtins(registry)
    outcome = await registry.dispatch("Plan", start(), ctx)
    assert not outcome.is_error
    fresh = ToolCtx(cwd=str(tmp_path), session_id="s", extra=dict(ctx.extra))
    got = await plan.handler({"action": "get"}, fresh)
    assert json.loads(got.text)["plan"]["revision"] == 1
    assert "Ship the requested fix" in plan.reminder(fresh)
    assert note.read_notes(ctx) == notes
    other = ToolCtx(cwd=str(tmp_path), session_id="other", extra=dict(ctx.extra))
    assert json.loads((await plan.handler({"action": "get"}, other)).text)["plan"]["revision"] == 0


async def test_host_failure_never_falls_back(tmp_path):
    def denied(args):
        raise ValueError("superseded")
    ctx = ToolCtx(cwd=str(tmp_path), session_id="s", extra={"session_plan": denied})
    outcome = await plan.handler(start(), ctx)
    assert outcome.is_error and outcome.text == "superseded"
    assert not list(tmp_path.rglob("*.sqlite3"))


async def test_recall_cap_counts_normalized_unique_ids_not_raw_array_length():
    seen = []
    def memories(ids, project=None):
        seen.append(ids)
        return []
    ctx = ToolCtx(cwd="/unused", session_id="s", extra={"recall_store": SimpleNamespace(memories_by_id=memories, memories=lambda: [])})
    await recall.handler({"ids": [" a ", "", "a", "  "] * 100}, ctx)
    assert seen == [["a"]]
    rejected = await recall.handler({"ids": [str(i) for i in range(11)]}, ctx)
    assert rejected.is_error and "10" in rejected.text

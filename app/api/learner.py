"""Owner-only view of the memory learner: its setup, recent passes and the
guidance AI Shuffle ships.

The memory learner is session reflection (fluid.codemode.reflection; the
continuous learner in fluid.codemode.continual is its rollback). What it
learns is listed, edited and undone with every other memory in
app.api.memories. The on/off switch and the daily call budget live in the
owner policy (``/api/v1/settings/owner-policy``).
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends

from app.api.auth import require_admin
from app.api.memories import _run
from app.core.fluid_memory import store_for_owner
from fluid.codemode import behavior, reflection

ACTIVITY_ROWS = 30

router = APIRouter(prefix="/api/v1/learner", tags=["learner"], dependencies=[Depends(require_admin)])


# ── status ───────────────────────────────────────────────────────────────
def _last_pass(store) -> dict:
    """The newest pass that called a model, from the store's pass log: its
    model and the daily budget it ran under. Empty when none has run."""
    try:
        lines = (Path(store.root) / ".synthesis-log.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("ran") is not False and row.get("model"):
            return row
    return {}


def _setup(store) -> dict[str, Any]:
    """The learner's switch, budget, today's calls and the model it last ran on.

    Passes run on each chat's own model and effort, so there is no single
    learner model to show: ``model`` is the latest pass's, and the budget and
    request size follow how that pass was billed."""
    from app.core.fluid_memory import learner_daily_calls, learner_enabled
    from fluid.codemode.continual import (
        BILLING_METERED,
        BILLING_SUBSCRIPTION,
        METERED_PROMPT_CHAR_LIMIT,
        SUBSCRIPTION_ASSUMED_WINDOW,
        SYNTH_MAX_TOKENS,
        learner_budget,
        prompt_char_limit,
    )

    last = _last_pass(store)
    # Rows written before passes recorded their billing are unknown (capped
    # as metered), never guessed from the budget's source.
    billing = last.get("billing") if last.get("billing") in (BILLING_SUBSCRIPTION, BILLING_METERED) else None
    setting = learner_daily_calls()
    budget = learner_budget(setting, billing)
    spent = store._facts.inference_budget()
    today = int(time.time() // 86400)
    # The most journal text one pass may send: what the last pass could send
    # (Synthesizer._size_request), else the default for its billing.
    recorded = last.get("prompt_limit")
    if isinstance(recorded, int) and not isinstance(recorded, bool) and recorded > 0:
        pass_chars = recorded
    elif billing == BILLING_SUBSCRIPTION:
        pass_chars = prompt_char_limit(SUBSCRIPTION_ASSUMED_WINDOW, SYNTH_MAX_TOKENS)
    else:
        pass_chars = min(prompt_char_limit(None, SYNTH_MAX_TOKENS), METERED_PROMPT_CHAR_LIMIT)
    return {
        "enabled": bool(learner_enabled()),
        "daily_calls_setting": int(setting or 0),
        "daily_cap": budget.daily,
        "cap_source": budget.source,
        "calls_today": int(spent.get("calls") or 0) if spent.get("day") == today else 0,
        "model": str(last["model"]) if last.get("model") else None,
        "billing": billing or "metered",
        "pass_chars": pass_chars,
        "mode": reflection.learner_mode(),
        "reflection": _last_reflection(store),
    }


def _last_reflection(store) -> dict[str, Any] | None:
    """The newest reflection row, ran or skipped: when, what happened and
    why, and the model and billing of the call (the chat's own route)."""
    try:
        lines = (Path(store.root) / ".synthesis-log.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("kind") != "reflection":
            continue
        error = str(row.get("error") or "")
        ran = row.get("ran") is not False
        return {
            "at": row.get("ts"),
            "outcome": _reflection_outcome(row, error),
            "reason": row.get("reason") if isinstance(row.get("reason"), str) else None,
            "signals": [str(s) for s in row.get("signals") or []][:4],
            "model": str(row["model"]) if ran and row.get("model") else None,
            "billing": row.get("billing") if ran and isinstance(row.get("billing"), str) else None,
        }
    return None


def _reflection_outcome(row: dict, error: str) -> str:
    if error.startswith("InferenceBudgetExhausted"):
        return "budget"
    outcome = row.get("outcome")
    if outcome == "ran":
        return "error" if error and not row.get("consumed") else "ok"
    if outcome in ("skipped", "error"):
        return outcome
    return "skipped" if row.get("ran") is False else "error" if error else "ok"


# ── activity ─────────────────────────────────────────────────────────────
def _activity(store, rule_text: dict[str, str],
              archived_text: dict[str, str] | None = None) -> list[dict]:
    """The learner's recent passes, newest first, from the store's pass log.
    Errors are shown by kind only: a validator message can quote fact text.
    ``archived_text`` is the archived rules' text, for the near-duplicates a
    pass merged."""
    archived_text = archived_text or {}
    try:
        lines = (Path(store.root) / ".synthesis-log.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows: list[dict] = []
    for line in reversed(lines):
        if len(rows) >= ACTIVITY_ROWS:
            break
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        changed = [str(c) for c in row.get("changed") or []]
        # A rule two steps of one pass changed (merged into twice) is one rule.
        rules = list(dict.fromkeys(c.split(":", 1)[1] for c in changed if c.startswith("rule:")))
        merged = list(dict.fromkeys(c.split(":", 1)[1] for c in changed if c.startswith("merged-rule:")))
        # A pass that changed something without a model call (a deterministic
        # merge) did its work: it is not "skipped".
        # Memories the one-time sort had count in the project they are about.
        moved = sum(1 for c in changed if c.startswith("moved-memory:"))
        landed = bool(rules or merged or moved)
        usage = row.get("usage") if isinstance(row.get("usage"), dict) else {}
        error = str(row.get("error") or "")
        reflected = row.get("kind") == "reflection"
        rows.append({
            "at": row.get("ts"),
            "kind": str(row.get("kind") or "pass"),
            "ran": row.get("ran") is not False,
            "read": int(row.get("consumed") or 0),
            "rules": [{"id": rid, "text": rule_text.get(rid)} for rid in rules],
            "memories": sum(1 for c in changed if c.startswith("memory")),
            # Near-duplicate rules archived into the pass's rules, each
            # pointing at the rule it was merged into: the owner sees what went.
            "merged": len(merged),
            "moved": moved,
            "merged_rules": [{"id": rid, "text": archived_text.get(rid) or rule_text.get(rid)}
                             for rid in merged],
            "input_tokens": int(usage.get("input_tokens") or 0) or None,
            "output_tokens": int(usage.get("output_tokens") or 0) or None,
            "outcome": (_reflection_outcome(row, error) if reflected
                        else "budget" if error.startswith("InferenceBudgetExhausted")
                        else "skipped" if ((row.get("ran") is False and not landed)
                                           or error.startswith("skipped:"))
                        else "error" if error else "ok"),
            "error_kind": error.split(":", 1)[0][:60] if error else None,
            "reason": row.get("reason") if reflected and isinstance(row.get("reason"), str) else None,
            "signals": [str(s) for s in row.get("signals") or []][:4] if reflected else [],
            "model": str(row["model"]) if row.get("model") and row.get("ran") is not False else None,
        })
    return rows


# ── built-in guidance ────────────────────────────────────────────────────
def _guidance() -> list[dict]:
    """The guidance blocks AI Shuffle ships in code, and which model
    families get each. Read-only: they change with releases."""
    from fluid.cli.prompt import FAMILY_GUIDANCE, GENERATION_GUIDANCE, GENERIC_FAMILY

    blocks: dict[str, dict] = {}
    packs = {**FAMILY_GUIDANCE, **GENERATION_GUIDANCE}
    for family, pack in packs.items():
        for block in pack:
            title, _, body = block.partition("\n")
            item = blocks.setdefault(block, {"title": title.lstrip("# ").strip(),
                                             "text": body.strip(), "families": []})
            label = "other models" if family == GENERIC_FAMILY else family
            if family == "gpt":
                label = "gpt (except gpt-6)"
            item["families"].append(label)
    return list(blocks.values())


def _overview():
    store = store_for_owner("local", initialize=False)
    doc = store._facts.snapshot(read_only=True)
    text = {state: {e["id"]: e["text"] for e in doc[state] if behavior.is_rule_key(e.get("key"))}
            for state in ("entries", "archived")}
    return {
        "setup": _setup(store),
        "activity": _activity(store, text["entries"], text["archived"]),
        "guidance": _guidance(),
    }


@router.get("")
async def learner_overview():
    return await _run(_overview)


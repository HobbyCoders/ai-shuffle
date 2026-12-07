"""Session reflection, the journal reap and the memory health check.

Reflection reads a chat's conversation only. The tool stream, subagent lines
and turns already reflected are never read again, so trimming them from a
full journal loses nothing: the reap takes them first and does not count
them, and the health check does not alarm about them. A busy worker used to
show "The learner read 0 of N journal entries" for good, with nearly every
one of those entries a tool call nobody was ever going to read.
"""

from __future__ import annotations

import json
import time

import pytest
from fluid.codemode import SkillStore, memory_health, reflection
from fluid.codemode import skills as skills_mod
from fluid.codemode.skills import JOURNAL_LOSS_FILE, read_journal_loss

pytestmark = pytest.mark.memory_reflection
DAY = 86400.0
MIDDAY = 1792065600.0  # 2026-10-15 12:00 UTC
PAD = "p" * 300


def chat(store, session: str, turns: int, mark: str) -> list[str]:
    """``turns`` user and assistant lines of one chat; returns their marks."""
    store.journal_context(session_id=session)
    marks = []
    for i in range(turns):
        for kind in ("user", "assistant"):
            marks.append(f"{mark}:{kind}:{i}")
            store.journal_append({"kind": kind, "text": f"line {i}", "mark": marks[-1], "pad": PAD})
    return marks


def tool_stream(store, session: str, count: int) -> None:
    store.journal_context(session_id=session)
    for i in range(count):
        store.journal_append({"kind": "tool", "name": "Grep", "input": "{}", "output": "x", "pad": PAD})
        store.journal_append({"kind": "cell", "code": f"print(Read(file_path='f{i}.py'))", "stdout": "x",
                              "host_calls": 1, "tools": ["Read"], "calls": [{"name": "Read", "ok": True}],
                              "pad": PAD})


def kept_marks(store) -> list[str]:
    return [e["mark"] for e in store.journal_entries() if e.get("mark")]


def overflow(store, monkeypatch, share: float = 0.95) -> None:
    """Shrink the cap so the journal sits at ``share`` of it."""
    monkeypatch.setattr(skills_mod, "JOURNAL_MAX_BYTES", int(store._journal_size() / share))


def reflected(store, session: str) -> None:
    reflection.ReflectionState(store.root).mark(session, time.time() + 1)


def write_log(store, rows: list[dict]) -> None:
    with (store.root / ".synthesis-log.jsonl").open("a") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def looked(ts: float, session: str) -> dict:
    return {"ts": ts, "kind": "reflection", "outcome": "skipped", "reason": "no_signal",
            "ran": False, "session": session, "turns": 3, "changed": []}


def ran(ts: float, session: str) -> dict:
    return {"ts": ts, "kind": "reflection", "outcome": "ran", "ran": True, "session": session,
            "signals": ["correction"], "consumed": 8, "rules": 1, "facts": 1,
            "changed": ["rule:m1", "memory:m2"]}


# ─── the reap ───────────────────────────────────────────────────────────────

def test_a_full_journal_drops_what_reflection_never_reads_and_counts_no_loss(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    # An open chat at the head holds the cursor in place: everything after it
    # is "unread" by position, though reflection needs only the open chats.
    open_marks = chat(store, "ses_open", 4, "open")
    done_marks = chat(store, "ses_done", 6, "done")
    tool_stream(store, "ses_open", 12)
    later_marks = chat(store, "ses_open", 2, "later")
    reflected(store, "ses_done")
    assert store.synth_cursor() == 0

    overflow(store, monkeypatch)
    dropped = store.reap_journal()

    assert dropped > 0
    kept = kept_marks(store)
    assert set(open_marks + later_marks) <= set(kept), "an open chat keeps every turn"
    assert len(kept) < len(open_marks + done_marks + later_marks), "the reflected chat's turns went"
    assert store._journal_size() <= skills_mod.JOURNAL_MAX_BYTES * skills_mod.JOURNAL_REAP_FRACTION
    # Nothing a reader needed went: no loss is recorded for the health check.
    record = read_journal_loss(store.root / JOURNAL_LOSS_FILE)
    assert not record or not record.get("dropped_unsynthesized")


def test_turns_of_an_open_chat_are_still_counted_when_nothing_else_is_left(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    marks = chat(store, "ses_open", 12, "open")
    overflow(store, monkeypatch)
    dropped = store.reap_journal()
    assert dropped and kept_marks(store) == marks[dropped:]
    record = read_journal_loss(store.root / JOURNAL_LOSS_FILE)
    assert record["dropped_unsynthesized"] == dropped
    assert set(record["dropped_by_kind"]) == {"user", "assistant"}


@pytest.mark.parametrize("fix", [
    "Use pnpm instead of npm on this project.",
    # Also a remember request: tier 3 either way, but the gate's correction
    # still needs the reply before it.
    "No, use pnpm instead. Remember that for this repo.",
])
def test_an_open_chats_correction_outlives_its_replies_and_the_tool_stream(tmp_path, monkeypatch, fix):
    # The default learner, never reflected. The owner asks, the assistant
    # answers, the owner corrects it; the journal is past its cap even after
    # the tool stream goes, so the reap has to drop turns reflection still
    # needs. The correction and the reply before it go last: the gate reads
    # a turn as a correction only after a reply.
    store = SkillStore(tmp_path)
    store.journal_context(session_id="ses_open")
    for kind, text, mark in (
        ("user", "Build the site, please.", "ask"),
        ("assistant", "Built it with npm.", "said"),
        ("user", fix, "fix"),
    ):
        store.journal_append({"kind": kind, "text": text, "mark": mark, "pad": PAD})
    replies = []
    for i in range(12):
        replies.append(f"reply:{i}")
        store.journal_append({"kind": "assistant", "text": f"ok {i}", "mark": replies[-1], "pad": PAD})
    tool_stream(store, "ses_open", 6)
    assert "correction" in reflection.gate(reflection.session_entries(store, "ses_open", 0.0))
    overflow(store, monkeypatch, share=0.95)
    monkeypatch.setattr(skills_mod, "JOURNAL_REAP_FRACTION", 0.3)
    dropped = store.reap_journal()
    kept = kept_marks(store)
    assert dropped and set(replies) - set(kept), "the scenario must drop turns reflection needs"
    assert "ask" not in kept, "the plain request is ordinary conversation"
    assert kept[:2] == ["said", "fix"], "the correction and the reply it follows go last"
    signals = reflection.gate(reflection.session_entries(store, "ses_open", 0.0))
    assert "correction" in signals, "reflection still reads the correction after the reap"


def test_a_reopened_chats_first_correction_outlives_newer_chatter(tmp_path, monkeypatch):
    # The chat was reflected before and its earlier reply is gone from the
    # journal; the owner reopens it with a correction. The gate reads it as
    # one (``continued``: the chat has a watermark), so the reap keeps it
    # past newer ordinary turns of the chat.
    store = SkillStore(tmp_path)
    watermark = time.time() - 60
    reflection.ReflectionState(store.root).mark("ses_open", watermark)
    store.journal_context(session_id="ses_open")
    store.journal_append({"kind": "user", "text": "No, use pnpm instead.", "mark": "fix", "pad": PAD})
    later = []
    for i in range(12):
        later.append(f"later:{i}")
        store.journal_append({"kind": "assistant", "text": f"ok {i}", "mark": later[-1], "pad": PAD})
    tool_stream(store, "ses_open", 6)
    overflow(store, monkeypatch, share=0.95)
    monkeypatch.setattr(skills_mod, "JOURNAL_REAP_FRACTION", 0.3)
    dropped = store.reap_journal()
    kept = kept_marks(store)
    assert dropped and set(later) - set(kept), "the scenario must drop turns reflection needs"
    assert kept[0] == "fix", "the reopened chat's correction goes last"
    entries = reflection.session_entries(store, "ses_open", watermark)
    assert "correction" in reflection.gate(entries, continued=True)


def test_the_continuous_learner_still_counts_every_dropped_line(tmp_path, monkeypatch):
    monkeypatch.setenv(reflection.LEARNER_SWITCH, "continuous")
    store = SkillStore(tmp_path)
    chat(store, "ses_open", 2, "open")
    tool_stream(store, "ses_open", 12)
    overflow(store, monkeypatch)
    dropped = store.reap_journal()
    assert dropped and read_journal_loss(store.root / JOURNAL_LOSS_FILE)["dropped_unsynthesized"] == dropped


# ─── the health check ───────────────────────────────────────────────────────

def busy_store(tmp_path, now: float) -> SkillStore:
    """A worker under reflection: most chats close with nothing to learn
    (no model call), a few are reflected, and tool calls fill the journal."""
    store = SkillStore(tmp_path)
    store.journal_context(session_id="ses_now")
    for i in range(10):
        store.journal_append({"kind": "user", "text": f"task {i}", "ts": now - 3600})
    for i in range(40):
        store.journal_append({"kind": "tool", "name": "Grep", "input": "{}", "output": "x",
                              "ts": now - 1800})
    rows = [looked(now - 3 * DAY + 600 * i, f"ses_quiet_{i}") for i in range(40)]
    rows += [ran(now - 2 * DAY + 3600 * i, f"ses_fix_{i}") for i in range(6)]
    write_log(store, rows)
    return store


def learner_signal(result: dict) -> dict:
    return next(s for s in result["signals"] if s["id"] == "learner")


def test_readings_from_before_reflection_are_not_an_alarm(tmp_path):
    """The state an older build left: every trimmed tool call counted as an
    entry "dropped unread", measured against a learner that read all lines."""
    now = MIDDAY
    store = busy_store(tmp_path, now)
    (store.root / JOURNAL_LOSS_FILE).write_text(json.dumps({
        "schema": 1, "dropped_unsynthesized": 50_000, "dropped_low_value": 47_000,
        "dropped_by_kind": {"tool": 30_000, "cell": 19_000, "user": 500, "assistant": 500}}))
    previous = {"journal_loss_samples": [[now - 3 * DAY, 0, 0, ""]],
                "journal_loss_kind_samples": [[now - 3 * DAY, {}]]}

    result = memory_health.check(store, now=now, previous=previous)

    learner = learner_signal(result)
    assert learner["state"] == "healthy" and not learner.get("alert"), learner["reason"]
    assert "dropped unread" not in learner["reason"]
    assert learner["detail"]["chats_without_signal_7d"] == 40
    assert learner["detail"]["passes_7d"] == 6 and learner["detail"]["failed_passes_7d"] == 0
    assert result["journal_loss_basis"] == "reflection"
    assert result["state"] == "healthy"

    # From here on the counters are compared like for like: no growth, no loss.
    again = memory_health.check(store, now=now + 7200, previous=result)
    assert learner_signal(again)["state"] == "healthy"
    assert learner_signal(again)["detail"]["dropped_3d"] == 0


def test_a_learner_that_only_finds_quiet_chats_has_run(tmp_path):
    """No model call in a week is not "Learning has not run" when reflection
    read every closed chat and none had a correction to learn from."""
    now = MIDDAY
    store = SkillStore(tmp_path)
    store.journal_context(session_id="ses_now")
    for i in range(30):
        store.journal_append({"kind": "user", "text": f"task {i}", "ts": now - 3600})
    write_log(store, [looked(now - 600 * (i + 1), f"ses_quiet_{i}") for i in range(20)])

    learner = learner_signal(memory_health.check(store, now=now))

    assert learner["state"] == "healthy", learner["reason"]
    assert learner["detail"]["passes_7d"] == 0 and learner["detail"]["chats_without_signal_7d"] == 20


def test_weeks_of_quiet_chats_are_not_a_learner_that_saves_nothing(tmp_path):
    """Past 14 days too: every chat was read and none had anything to learn
    from, so there is nothing for the owner to look at."""
    now = MIDDAY
    store = SkillStore(tmp_path)
    store.journal_context(session_id="ses_now")
    for i in range(30):
        store.journal_append({"kind": "user", "text": f"task {i}", "ts": now - 3600})
    write_log(store, [looked(now - DAY * (i + 1), f"ses_quiet_{i}") for i in range(20)])

    learner = learner_signal(memory_health.check(store, now=now))

    assert learner["state"] == "healthy", learner["reason"]
    assert learner["detail"]["passes_7d"] == 0

    # A learner that ran on chats with something to learn and still saved
    # nothing for that long is the case the check is for.
    write_log(store, [{**ran(now - 3600, "ses_fix"), "rules": 0, "facts": 0, "changed": []}])
    assert "saved no fact in 14 days" in learner_signal(memory_health.check(store, now=now))["reason"]


def test_turns_lost_before_they_were_reflected_still_raise_the_alarm(tmp_path):
    now = MIDDAY
    store = busy_store(tmp_path, now)
    first = memory_health.check(store, now=now - 3 * DAY)
    assert first["journal_loss_basis"] == "reflection"
    (store.root / JOURNAL_LOSS_FILE).write_text(json.dumps({
        "schema": 1, "dropped_unsynthesized": 900,
        "dropped_by_kind": {"user": 500, "assistant": 400}}))

    learner = learner_signal(memory_health.check(store, now=now, previous=first))

    assert learner["state"] == "attention" and learner["alert"]
    assert learner["detail"]["dropped_3d"] == 900

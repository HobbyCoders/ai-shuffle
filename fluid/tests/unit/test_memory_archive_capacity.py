"""Capacity distinguishes actionable refusals, recent cleanup and quiet history.

The archive has no size limit: the only automatic permanent deletion is an
archived agent fact removed ARCHIVE_RETENTION after it expired. These tests
drive that real path (facts saved in the past, then a save today runs the
maintenance that removes them) and read the loss record it writes.
"""
import time

import pytest
from fluid.codemode import facts, memory_health
from fluid.codemode.skills import SkillStore


def capacity(result):
    return next(s for s in result["signals"] if s["id"] == "capacity")


def lose(store, monkeypatch, count, topic="receipt"):
    """Make ``count`` real automatic deletions: save agent facts long enough
    ago that they expired and outlived the archive's retention, then save one
    fact today so maintenance removes them."""
    real = time.time
    then = real() - facts.AGENT_TTL - facts.ARCHIVE_RETENTION - 2 * memory_health.DAY
    monkeypatch.setattr(facts.time, "time", lambda: then)
    for i in range(count):
        store.save_memory(f"Old backend {topic} number {i}", durable=True)
    monkeypatch.setattr(facts.time, "time", real)
    store.save_memory(f"Current backend {topic} after {count} old ones", durable=True)


def fill(store, monkeypatch):
    lose(store, monkeypatch, 2)
    for i in range(3):
        store.save_memory(f"Durable backend receipt number {i}", durable=True)


def test_the_archive_has_no_size_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(facts, "MAX_AGENT_LIVE", 2)
    store = SkillStore(tmp_path)
    for i in range(12):
        store.save_memory(f"Durable backend receipt number {i}", durable=True)
    assert len(store.memories()) == 2
    assert len(store.archived_memories()) == 10
    assert "losses" not in store._facts.snapshot()


def test_a_full_store_keeps_new_facts_and_learned_rules(tmp_path, monkeypatch):
    """Ranked by use alone, a full store archived every new fact at the next
    save and every learned rule first: neither had been counted as used."""
    from fluid.codemode import behavior

    monkeypatch.setattr(facts, "MAX_AGENT_LIVE", 8)  # so two new facts are spared
    real = time.time
    store = SkillStore(tmp_path)
    monkeypatch.setattr(facts.time, "time", lambda: real() - 30 * memory_health.DAY)
    used = [store.save_memory(f"Used backend receipt number {i}", durable=True) for i in range(8)]
    rule = "When naming a branch: use the ticket number."
    store.save_memory(rule, provenance="user", durable=True, key=behavior.rule_key("all", rule),
                      when="When working with the owner")
    monkeypatch.setattr(facts.time, "time", real)
    monkeypatch.setattr(store._facts._db, "recent_uses", lambda since: {m.id: 5 for m in used})
    for i in range(4):
        store.save_memory(f"Fresh frontend finding number {i}", durable=True)

    live = {m.text for m in store.memories()}
    assert rule in live
    assert {t for t in live if t.startswith("Fresh")} == {
        "Fresh frontend finding number 2", "Fresh frontend finding number 3"}
    # A burst of new facts takes its fixed share and no more.
    assert sum(t.startswith("Used") for t in live) == 6


def test_an_older_workers_archived_rules_do_not_all_come_back(tmp_path):
    """Older builds moved learned rules to the archive for room without
    retiring them, and a merge makes those live again."""
    from fluid.codemode import behavior

    old, here = SkillStore(tmp_path / "old"), SkillStore(tmp_path / "here")
    extra = 6
    for i in range(behavior.MAX_LEARNED_RULES + extra):
        rule = f"When doing task {i}: use tool {i}."
        old.save_memory(rule, provenance="user", durable=True, key=behavior.rule_key("all", rule),
                        when="When working with the owner")
    own = "When shipping: tag the build."
    kept = old.save_memory(own, provenance="user", durable=True, protected=True,
                           key=behavior.rule_key("all", own), when="When working with the owner")
    packet = old._facts.export()
    oldest = min((e for e in packet["entries"] if not e.get("protected")), key=lambda e: e["updated_at"])
    for _ in range(2):  # a replay changes nothing
        here._facts.merge(packet)
        live = [m for m in here.memories() if behavior.is_rule_key(m.key)]
        learned = {m.text for m in live if not m.protected}
        assert len(learned) == behavior.MAX_LEARNED_RULES
        assert oldest["text"] not in learned and kept.text in {m.text for m in live}


def _learn(store, i):
    from fluid.codemode import behavior

    rule = f"When doing task {i}: use tool {i}."
    return store.save_memory(rule, provenance="user", durable=True, key=behavior.rule_key("all", rule),
                             when="When working with the owner")


def _live_rules(store):
    from fluid.codemode import behavior

    return {m.text for m in store.memories() if behavior.is_rule_key(m.key) and not m.protected}


def test_a_rule_learned_again_stays_after_the_next_merge(tmp_path):
    from fluid.codemode import behavior

    old, here = SkillStore(tmp_path / "old"), SkillStore(tmp_path / "here")
    for i in range(behavior.MAX_LEARNED_RULES + 2):
        _learn(old, i)
    here._facts.merge(old._facts.export())
    first = "When doing task 0: use tool 0."
    assert first not in _live_rules(here)
    _learn(here, 0)
    for _ in range(2):
        here._facts.merge(old._facts.export())
        old._facts.merge(here._facts.export())
        assert first in _live_rules(here) and first in _live_rules(old)
    assert _live_rules(here) == _live_rules(old)
    assert len(_live_rules(here)) == behavior.MAX_LEARNED_RULES


def test_an_expired_rule_takes_no_place_from_a_live_one(tmp_path, monkeypatch):
    from fluid.codemode import behavior

    old, here = SkillStore(tmp_path / "old"), SkillStore(tmp_path / "here")
    for i in range(behavior.MAX_LEARNED_RULES + 3):
        _learn(old, i)
    packet = old._facts.export()
    newest = sorted(packet["entries"], key=lambda e: e["updated_at"])[-3:]
    for entry in newest:
        entry["expires_at"] = time.time() - 60
    here._facts.merge(packet)
    live = _live_rules(here)
    assert len(live) == behavior.MAX_LEARNED_RULES
    assert not live & {e["text"] for e in newest}


def test_a_predecessor_restored_by_a_merge_stays_inside_the_limit(tmp_path):
    """A deletion made on one worker brings back what the deleted rule had
    replaced; rules learned elsewhere meanwhile must not push past the limit."""
    from fluid.codemode import behavior

    one, two = SkillStore(tmp_path / "one"), SkillStore(tmp_path / "two")
    before = _learn(one, 0)
    after = "When doing task 0: use the newer tool."
    keeper = one.save_memory(after, provenance="user", durable=True, key=behavior.rule_key("all", after),
                             when="When working with the owner", replaces=[before.id])
    for i in range(1, behavior.MAX_LEARNED_RULES):
        _learn(one, i)
    two._facts.merge(one._facts.export())
    _learn(two, 99)
    one.delete_memory(keeper.id)
    two._facts.merge(one._facts.export())
    assert len(_live_rules(two)) <= behavior.MAX_LEARNED_RULES
    assert after not in _live_rules(two)


def test_loss_counters_are_local_not_imported_from_replicas(tmp_path, monkeypatch):
    source = SkillStore(tmp_path / "source")
    fill(source, monkeypatch)
    packet = source._facts.export()
    assert "losses" not in packet
    assert source._facts.snapshot()["losses"]["expired_archived"] == 2

    replica = SkillStore(tmp_path / "replica")
    replica._facts.merge(packet)
    # The source's two deletion events are local accounting, not replicated.
    assert replica._facts.snapshot().get("losses", {}).get("expired_archived", 0) == 0


class Clock:
    def __init__(self, monkeypatch):
        self.now = time.time()
        monkeypatch.setattr(facts.time, "time", lambda: self.now)

    def past_retention(self):
        self.now += facts.ARCHIVE_RETENTION + 3 * memory_health.DAY


def _copy(origin, n, at, expires_at, topic):
    return {"id": f"m{n}", "origin": origin, "text": f"Synthetic {topic} receipt {n} for replay accounting",
            "scope": "global", "provenance": "session", "revision": 1, "clock": {origin: 1},
            "created_at": at, "updated_at": at, "expires_at": expires_at, "uses": 0}


def _packet(store, origin, entries):
    return {"schema": facts.SCHEMA, "owner": store._facts.owner, "store_id": origin,
            "entries": entries, "tombstones": [], "forgotten": ""}


def _held(store):
    return {e.id for e in store.memories() + store.archived_memories()}


def test_expired_copy_replayed_by_a_replica_is_counted_once(tmp_path, monkeypatch):
    clock = Clock(monkeypatch)
    source = SkillStore(tmp_path / "source")
    source.save_memory("An inferred receipt that will expire")
    packet = source._facts.export()
    replica = SkillStore(tmp_path / "replica")
    replica._facts.merge(packet)
    clock.now += facts.AGENT_TTL
    clock.past_retention()
    for _ in range(5):
        replica._facts.merge(packet)
    assert replica._facts.snapshot()["losses"]["expired_archived"] == 1


def test_copy_never_held_here_is_not_a_local_loss(tmp_path, monkeypatch):
    clock = Clock(monkeypatch)
    replica = SkillStore(tmp_path)
    ended = clock.now - 2 * facts.ARCHIVE_RETENTION
    replica._facts.merge(_packet(replica, "peer-a", [_copy("peer-a", n, ended, ended, "expired")
                                                    for n in range(40)]))
    # The peer that kept them counts its own deletions; this store never did.
    assert "losses" not in replica._facts.snapshot()
    assert _held(replica) == set()


# Past the 2048 keys the first version of this fix kept, so an evicting
# list would forget the first packet's copies before it is replayed.
FLOOD = 2100


def test_expired_copies_replayed_after_many_later_deletions_stay_counted_once(tmp_path, monkeypatch):
    clock = Clock(monkeypatch)
    replica = SkillStore(tmp_path)
    first = _packet(replica, "peer-a", [_copy("peer-a", n, clock.now, clock.now + memory_health.DAY, "first")
                                        for n in range(40)])
    replica._facts.merge(first)
    clock.past_retention()
    assert replica._facts.snapshot()["losses"]["expired_archived"] == 40
    replica._facts.merge(_packet(replica, "peer-b", [
        _copy("peer-b", n, clock.now, clock.now + memory_health.DAY, "flood") for n in range(FLOOD)]))
    clock.past_retention()
    losses = replica._facts.snapshot()["losses"]
    total, stamp = losses["expired_archived"], losses["last_expired_archived_at"]
    assert total == 40 + FLOOD
    for _ in range(3):
        clock.now += memory_health.DAY
        replica._facts.merge(first)
        losses = replica._facts.snapshot()["losses"]
        assert losses["expired_archived"] == total
        assert losses["last_expired_archived_at"] == stamp
    assert _held(replica) == set()


def test_loss_record_keeps_no_replay_memory_and_survives_a_restart(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    fill(store, monkeypatch)
    lose(store, monkeypatch, 4, topic="extra receipt")
    clock = Clock(monkeypatch)
    packet = store._facts.export()
    losses = store._facts.snapshot()["losses"]
    assert set(losses) == {"expired_archived", "last_expired_archived_at"}
    assert losses["expired_archived"] == 6
    reopened = SkillStore(tmp_path)
    clock.now += 1
    for _ in range(3):
        reopened._facts.merge(packet)
    assert reopened._facts.snapshot()["losses"] == losses


def test_held_fact_replaced_and_dropped_counts_but_its_replays_do_not(tmp_path, monkeypatch):
    clock = Clock(monkeypatch)
    replica = SkillStore(tmp_path)
    soon = clock.now + memory_health.DAY
    copy = _copy("peer-a", 1, clock.now, soon, "held")
    twin = dict(copy, id="m2")  # the same text under another ID
    replica._facts.merge(_packet(replica, "peer-a", [copy, twin]))
    clock.past_retention()
    assert replica._facts.snapshot()["losses"]["expired_archived"] == 2
    kept = _copy("peer-a", 3, clock.now, clock.now + 365 * memory_health.DAY, "kept")
    replica._facts.merge(_packet(replica, "peer-a", [kept]))
    # A peer's newer version of a fact held here arrives already expired:
    # this store loses a fact it held, so that counts once.
    ended = clock.now - 2 * facts.ARCHIVE_RETENTION
    edited = dict(kept, text="A rewritten synthetic receipt for replay accounting", revision=2,
                  clock={"peer-a": 2}, expires_at=ended)
    replica._facts.merge(_packet(replica, "peer-a", [edited]))
    assert replica._facts.snapshot()["losses"]["expired_archived"] == 3
    for _ in range(3):
        replica._facts.merge(_packet(replica, "peer-a", [copy, twin, edited]))
    assert replica._facts.snapshot()["losses"]["expired_archived"] == 3


def test_repeated_local_save_deduplicates_and_records_no_loss(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    fill(store, monkeypatch)
    existing = store.memories()[0]
    before = store._facts.snapshot()
    ids = {e["id"] for e in before["entries"] + before["archived"]}
    for _ in range(10):
        saved = store.save_memory(existing.text, durable=True)
        assert saved.id == existing.id
    after = store._facts.snapshot()
    assert {e["id"] for e in after["entries"] + after["archived"]} == ids
    assert after["losses"] == before["losses"]


def test_loss_growth_is_sampled_and_quiet_full_tiers_do_not_alert_forever(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    fill(store, monkeypatch)
    now = time.time()
    first = memory_health.check(store, now=now)
    lose(store, monkeypatch, 1, topic="later receipt")
    second = memory_health.check(store, now=now + memory_health.LOSS_SAMPLE_EVERY, previous=first)
    assert capacity(second)["state"] == "attention"
    assert capacity(second)["detail"]["archive_dropped_in_window"] == 1
    assert len(second["archive_loss_samples"]) == 2
    quiet = capacity(memory_health.check(store, now=now + 30 * memory_health.DAY, previous=second))
    assert quiet["state"] == "healthy" and not quiet["alert"]
    assert quiet["detail"]["archive_expired_total"] == 3
    assert "recorded 3 permanent deletions" in quiet["reason"]
    assert "No further archive deletions were recorded in the past 3 days" in quiet["reason"]


def test_counter_reset_is_unknown_growth_not_a_negative_loss(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    fill(store, monkeypatch)
    previous = memory_health.check(store)
    previous["archive_loss_samples"] = [[time.time() - 100, 0, 999]]
    s = capacity(memory_health.check(store, previous=previous))
    assert s["detail"]["archive_loss_counter_reset"]
    assert s["detail"]["archive_dropped_in_window"] is None
    assert "The deletion record restarted, so earlier losses are unknown" in s["reason"]
    assert "recorded 2 permanent deletions" in s["reason"]


def test_legacy_counter_without_timestamp_is_visible_without_attention(tmp_path):
    _, detail = memory_health._archive_loss_samples({"losses": {"archive_dropped": 80}}, time.time(), {})
    s = memory_health._capacity_signal(SkillStore(tmp_path), [], [], detail)
    assert s["state"] == "healthy" and not s["alert"]
    assert s["detail"]["archive_dropped_in_window"] is None
    assert "recorded 80 permanent deletions" in s["reason"]
    assert "Some older deletion times are unknown" in s["reason"]


def test_expiry_deletions_are_counted_through_actual_maintenance(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    fill(store, monkeypatch)
    now = time.time() + 1000 * memory_health.DAY
    monkeypatch.setattr(facts.time, "time", lambda: now)
    store.reap()  # the periodic writer; the health check itself only reads
    s = capacity(memory_health.check(store, now=now))
    assert s["detail"]["archive_dropped_total"] == 0
    # The two old ones, then every fact saved today: idle past its TTL and
    # then a year in the archive.
    assert s["detail"]["archive_expired_total"] == 6
    assert s["detail"]["archive_deleted_total"] == 6
    assert "(a year after they expired)" in s["reason"]
    assert s["alert"]


def test_expiry_counter_does_not_invent_growth_against_legacy_overflow_sample(tmp_path):
    now = time.time()
    _, detail = memory_health._archive_loss_samples(
        {"losses": {"archive_dropped": 2, "expired_archived": 90}}, now,
        {"archive_loss_samples": [[now - 30, 2]]})
    assert detail["archive_dropped_in_window"] is None
    assert not detail["archive_loss_recent"] and detail["archive_loss_time_unknown"]


def test_full_owner_capacity_precedes_loss_and_new_refusal_notifies_in_old_stretch(tmp_path, monkeypatch):
    monkeypatch.setattr(facts, "MAX_EXPLICIT", 2)
    store = SkillStore(tmp_path)
    store.save_memory("First explicit owner rule", protected=True)
    store.save_memory("Second explicit owner rule", protected=True)
    fill(store, monkeypatch)
    now = time.time()
    first = memory_health.run(store, now=now)
    memory_health.mark_notified(store, now=now)
    monkeypatch.setattr(facts.time, "time", lambda: now + 60)
    with pytest.raises(ValueError):
        store.save_memory("Third explicit owner rule", protected=True)
    second = memory_health.run(store, now=now + 60)
    s = capacity(second)
    assert s["reason"].startswith("Memory is full: 2 user-saved facts")
    assert "recorded 2 permanent deletions" in s["reason"]
    assert "nothing to change" not in s["reason"]
    assert first["alert_since"] != second["alert_since"]
    assert second["notify"]  # no 24h suppression behind the old loss/full alert
    memory_health.mark_notified(store, now=now + 60)
    assert not memory_health.run(store, now=now + 120)["notify"]


def test_archive_cleanup_excludes_live_and_archived_owner_kept_facts(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    old = store.save_memory("The owner's earlier explicit rule", protected=True)
    new = store.save_memory("The owner's explicit correction", protected=True, replaces=[old.id])
    live = store.save_memory("The owner's independent explicit rule", protected=True)
    fill(store, monkeypatch)
    snapshot = store._facts.snapshot()
    assert snapshot["losses"]["expired_archived"] > 0
    assert old.text in {e["text"] for e in snapshot["archived"]}
    assert {new.text, live.text} <= {e["text"] for e in snapshot["entries"]}
    future = time.time() + 1000 * memory_health.DAY
    monkeypatch.setattr(facts.time, "time", lambda: future)
    snapshot = store._facts.snapshot()
    assert {old.text, new.text, live.text} <= {
        e["text"] for e in snapshot["entries"] + snapshot["archived"]}

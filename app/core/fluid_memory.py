"""Shared user-memory routing for native, delegated and network consumers."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path


def skills_root() -> Path:
    from app.core.config import settings
    return Path(settings.fluid_skills_dir) if settings.fluid_skills_dir else settings.effective_data_dir / "fluid" / "skills"


def prose_skills_root() -> Path:
    """User-level prose skills (``<name>/SKILL.md``): the directory fluid's
    discovery reads as its global skill scope, which is ``~/.fluid/skills``.

    This is the source of truth the network replicates. It is deliberately
    not under the data dir: native sessions and the delegated leg's
    "# More skills" list read only this path, so a copy anywhere else would
    have to be mirrored back here to be seen. Docker keeps it on the
    ``fluid-settings`` volume.
    """
    from fluid.context.instructions import skill_search_roots
    return next(root for root, scope in skill_search_roots(".", include_project=False) if scope == "global")


def owner_root(owner: str) -> Path:
    if owner == "local":
        return skills_root()  # existing installation-owner store; never an API user's store
    if not owner.startswith("api:") or not owner[4:]:
        raise ValueError("Unknown memory owner")
    return skills_root() / ".users" / hashlib.sha256(owner.encode()).hexdigest()


def store_for_owner(owner: str, *, initialize: bool = True):
    """Resolve a store; read-only observers can skip directory/journal setup."""
    from fluid.codemode.skills import SkillStore
    return SkillStore(owner_root(owner), owner=owner, initialize=initialize)


def save_detected_owner_fact(text: str, key: str, source: str) -> bool:
    """Insert a bounded identity observation; never rewrite any remembered slot.

    Reuse Remember's validation, deletion barriers, tiers and replication. The
    check and save share its reentrant file lock so a concurrent correction wins.
    Detected facts are inferred, not user-requested saves or access grants.
    """
    from fluid.codemode.facts import fingerprint
    from fluid.codemode.transactions import file_transaction

    store = store_for_owner("local")
    with file_transaction(store._facts.lock):
        snapshot = store._load_memories()
        entries = snapshot["entries"] + snapshot["archived"]
        if any(
            entry.get("scope", "global") == "global"
            and (entry.get("key") == key or fingerprint(entry["text"]) == fingerprint(text))
            for entry in entries
        ):
            return False
        store.save_memory(
            text, scope="global", key=key, provenance="session",
            source_session=source, protected=False, durable=False, automatic=True,
        )
    return True


def session_memory(session_id: str | None, cwd: str | None = None):
    """The store and project key of the principal running ``session_id``.

    Only the session row picks the owner, so a failed lookup raises and never
    reads as the installation owner. Do not gate this on
    ``settings.managed_database_available()``: see its docstring.
    """
    from fluid.codemode.skills import project_key_for

    from app.core.api_user_scope import session_api_user_id
    from app.db.sessions import get_session, get_session_by_sdk_id
    if not session_id:
        raise ValueError("Cannot resolve memory ownership without a session")
    session = get_session(session_id) or get_session_by_sdk_id(session_id)
    if not session:
        raise ValueError("Memory session does not exist")
    principal = session_api_user_id(session)
    owner = f"api:{principal}" if principal else "local"
    project = session.get("project_v2_id") or session.get("project_id")
    return store_for_owner(owner), f"project:{project}" if project else project_key_for(cwd)


def stores():
    """Existing stores only; no user-controlled path is accepted."""
    from fluid.codemode.facts import owner_store_dirs, store_exists
    from fluid.codemode.skills import SkillStore
    root = skills_root()
    if store_exists(root):
        yield store_for_owner("local")
    for path, owner in owner_store_dirs(root):
        try:
            if owner_root(owner) == path:
                yield SkillStore(path, owner=owner)
        except ValueError:
            continue


# Diagnostics are opt-in and bounded independently of journal retention. Do not
# instantiate SkillStore here: observing a missing store must not create it.
JOURNAL_DIAGNOSTIC_STORES = 32
JOURNAL_DIAGNOSTIC_BYTES = 8 * 1024 * 1024
JOURNAL_DIAGNOSTIC_META_BYTES = 256 * 1024


def journal_diagnostics() -> dict:
    """Content-free, best-effort coverage of this worker's configured stores.

    Count newline bytes, never parse journal entries or return paths/identities.
    Concurrent rewrites, caps and unreadable files are explicit, not zero loss.
    Process counters are separate from retained filesystem coverage.
    """
    import json
    import os
    import stat
    import time

    from fluid.codemode.skills import (
        JOURNAL_LOSS_EVENTS,
        JOURNAL_LOSS_FILE,
        JOURNAL_MAX_BYTES,
        LEARNER_SILENCE_ALARM_SECONDS,
        journal_metrics,
        learner_silence_seconds,
        read_journal_loss,
    )

    started = time.perf_counter()
    root = skills_root()
    candidates = [root]
    discovery_incomplete = False
    users = root / ".users"
    try:
        if users.is_symlink():
            discovery_incomplete = True
        elif users.exists():
            with os.scandir(users) as entries:
                for index, entry in enumerate(entries):
                    if index >= JOURNAL_DIAGNOSTIC_STORES - 1:
                        discovery_incomplete = True
                        break
                    if (len(entry.name) == 64 and all(c in "0123456789abcdef" for c in entry.name)
                            and entry.is_dir(follow_symlinks=False)):
                        candidates.append(Path(entry.path))
                    else:
                        discovery_incomplete = True
    except OSError:
        discovery_incomplete = True

    result = {
        "scope": "configured_worker_stores", "snapshot_atomic": False,
        "stores_examined": 0, "journals_found": 0, "journals_incomplete": 0,
        "discovery_incomplete": discovery_incomplete, "retained_bytes": 0,
        "retained_entries_known": 0, "consumed_entries_known": 0,
        "pending_entries_known": 0, "journals_at_byte_cap": 0,
        "bytes_scanned": 0, "scan_budget_bytes": JOURNAL_DIAGNOSTIC_BYTES,
        "per_journal_byte_cap": JOURNAL_MAX_BYTES,
        # Stores whose learner has run passes for the alarm window without
        # writing a fact (meta.json "learner_yield"; see Synthesizer._track_yield).
        "learner_silent_stores": 0,
        "learner_silence_alarm_seconds": LEARNER_SILENCE_ALARM_SECONDS,
    }
    # Persisted per-store loss records (journal_loss.json): counts and times
    # only, surviving restarts and shared by every worker over the store.
    history = {
        "scope": "persisted_per_store", "stores_with_history": 0,
        **{name: 0 for name in JOURNAL_LOSS_EVENTS},
        "first_at": None, "last_at": None, "last_quota_at": None,
    }
    result["loss_history"] = history

    def fold_history(directory):
        record = read_journal_loss(directory / JOURNAL_LOSS_FILE)
        if not record:
            return
        history["stores_with_history"] += 1
        for name in JOURNAL_LOSS_EVENTS:
            history[name] += record[name]
        for name, pick in (("first_at", min), ("last_at", max), ("last_quota_at", max)):
            if name in record:
                current = history[name]
                history[name] = record[name] if current is None else pick(current, record[name])

    def read_regular(path, limit):
        # Never follow links or block on FIFOs/devices placed in a store. The
        # fstat check also covers a replacement between lstat and open.
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("Not a regular file")
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode):
                raise ValueError("Not a regular file")
            data = stream.read(limit)
        after = path.stat()
        identity = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns)
        return data, opened.st_size, identity(before) == identity(opened) == identity(after)

    for directory in candidates:
        result["stores_examined"] += 1
        try:
            if directory.is_symlink():
                raise ValueError("Linked store")
            fold_history(directory)
            budget = max(0, JOURNAL_DIAGNOSTIC_BYTES - result["bytes_scanned"])
            data, size, stable = read_regular(directory / "journal.jsonl", min(JOURNAL_MAX_BYTES, budget))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            result["journals_incomplete"] += 1
            continue
        result["journals_found"] += 1
        result["retained_bytes"] += size
        result["bytes_scanned"] += len(data)
        result["journals_at_byte_cap"] += int(size >= JOURNAL_MAX_BYTES)
        if not stable or len(data) != size:
            result["journals_incomplete"] += 1
            continue
        entries = data.count(b"\n") + int(bool(data) and not data.endswith(b"\n"))
        result["retained_entries_known"] += entries
        try:
            meta, meta_size, meta_stable = read_regular(directory / "meta.json", JOURNAL_DIAGNOSTIC_META_BYTES)
            if not meta_stable or len(meta) != meta_size:
                raise ValueError("Incomplete metadata")
            meta_doc = json.loads(meta)
            cursor = meta_doc.get("synth_cursor", 0)
            if type(cursor) is not int or cursor < 0:
                raise ValueError("Invalid cursor")
            silence = learner_silence_seconds(meta_doc.get("learner_yield"), time.time())
            result["learner_silent_stores"] += int(silence >= LEARNER_SILENCE_ALARM_SECONDS)
        except FileNotFoundError:
            cursor = 0
        except (OSError, ValueError, AttributeError):
            result["journals_incomplete"] += 1
            continue
        consumed = min(entries, cursor)
        result["consumed_entries_known"] += consumed
        result["pending_entries_known"] += entries - consumed
    result["coverage_complete"] = not result["discovery_incomplete"] and result["journals_incomplete"] == 0
    result["process_events"] = journal_metrics()
    now = time.time()
    last_quota = history["last_quota_at"]
    history["last_quota_age_seconds"] = None if last_quota is None else max(0.0, now - last_quota)
    # Records are written at most once per warning window, so they can trail
    # the newest loss; "recent" therefore uses an hour, not the 60s window.
    history["saturation_observed_last_hour"] = last_quota is not None and now - last_quota < 3600
    result["collection_ms"] = (time.perf_counter() - started) * 1000
    return result


# The health check (fluid.codemode.memory_health) runs at most this often per
# store, and sooner when a curation pass has run since the last check.
HEALTH_INTERVAL_SECONDS = 3600


def learner_daily_calls() -> int:
    """The owner's learner budget setting (owner policy
    ``learner_daily_calls``; 0 is automatic). Every learner reads it at pass
    time, so a change applies from the next pass without a restart."""
    from app.core import owner_settings
    return owner_settings.learner_daily_calls()


def learner_enabled() -> bool:
    """The owner's learner switch (owner policy ``learner_enabled``). Off,
    passes return before any model call; read at pass time.

    A switch that cannot be read (database down) counts as off: what a pass
    saves is not unsaved when the switch turns out to be off, while a chat
    that was not read, or a fact left waiting, is picked up once the switch
    reads on again."""
    from app.core import owner_settings
    try:
        return owner_settings.learner_enabled(strict=True)
    except owner_settings.SettingUnreadable:
        return False


def project_names() -> dict[str, str]:
    """The installation's projects by the scope their memories are kept under.
    Blocking."""
    from app.db.projects_v2 import list_projects_v2

    return {f"project:{row['id']}": row["name"] for row in list_projects_v2()
            if row.get("name") and (row.get("settings") or {}).get("forgotten") is not True}


def learner_billing(provider_type: str | None, auth_mode: str | None) -> str | None:
    """How a learner pass on a provider row of this shape is billed:
    ``"subscription"`` for a flat-rate sign-in (ChatGPT, SuperGrok, a Claude
    plan, an Antigravity Google sign-in:
    ``credential_gate.provider_row_is_subscription``), ``"metered"`` for any
    other row. No row means the pass runs on the Claude Code CLI leg, billed
    as Claude's current auth mode is (``usage_attribution.claude_billing``);
    None when that is unreadable (unknown, so capped as metered)."""
    if not provider_type and not auth_mode:
        from app.core.usage_attribution import BILLING_SUBSCRIPTION, claude_billing
        billing = claude_billing()
        if billing is None:
            return None
        return "subscription" if billing == BILLING_SUBSCRIPTION else "metered"
    from app.core.credential_gate import provider_row_is_subscription
    return "subscription" if provider_row_is_subscription(provider_type, auth_mode) else "metered"


def _learning_enabled() -> bool:
    from app.core.config import settings
    return bool(settings.fluid_continual)


def health_due(store, now: float) -> bool:
    from fluid.codemode import memory_health
    checked = float(memory_health.load_state(store).get("checked_at") or 0)
    if now - checked >= HEALTH_INTERVAL_SECONDS:
        return True
    meta = store._load_meta()
    curated = max(float(meta.get("last_consolidated_at") or 0), float(meta.get("last_curated_at") or 0))
    return curated > checked


def check_health(store, now: float | None = None) -> dict:
    """Repair, check and record one store (no model calls)."""
    from fluid.codemode import memory_health
    return memory_health.run(store, now=now, learning_enabled=_learning_enabled())


def owner_health() -> dict:
    """The installation owner's memory health in its owner-facing shape.

    Read-only: the last recorded run, or a fresh check without repairs when
    none was recorded within two intervals. Observing a missing store does
    not create it.
    """
    import time

    from fluid.codemode import memory_health
    from fluid.codemode.facts import store_exists
    root = skills_root()
    if not store_exists(root):
        return {"state": "healthy", "checked_at": None, "signals": [], "repairs": []}
    store = store_for_owner("local")
    state = memory_health.load_state(store)
    if time.time() - float(state.get("checked_at") or 0) > 2 * HEALTH_INTERVAL_SECONDS:
        fresh = memory_health.check(store, learning_enabled=_learning_enabled(), previous=state)
        state = {**state, **fresh}
    return memory_health.summary(state)


def _health_notification(state: dict) -> str:
    from fluid.codemode import memory_health
    reasons = [s["reason"] for s in memory_health.alert_signals(state)]
    text = " ".join(reasons[:2])
    if len(reasons) > 2:
        text += f" ({len(reasons) - 2} more.)"
    return text + " Details are in Settings, Memory."


async def _announce_health(owner: str, store, state: dict) -> None:
    """One bell notification per stretch of alerts (memory lost or
    refused, see ``memory_health._signal``); never raises."""
    import logging
    try:
        from fluid.codemode import memory_health

        from app.services.notification_service import emit_notification
        user_id = "admin" if owner == "local" else owner.removeprefix("api:")
        sent = await emit_notification(
            user_id,
            severity="warning",
            title="Memory needs attention",
            message=_health_notification(state),
            category="memory_health",
            surface="notification",
            persist=True,
        )
        if sent is not None:
            import asyncio
            await asyncio.to_thread(memory_health.mark_notified, store)
    except Exception:  # A notification never stops maintenance.
        logging.getLogger(__name__).warning("Memory health notification failed", exc_info=True)


def sweep_memories(now: float | None = None) -> list[tuple[str, object, dict]]:
    """One maintenance batch over every store: reap, purge, save what still
    waits in the review inbox of older builds, and the health check when
    due. Returns ``(owner, store, state)`` for each store whose health
    should be announced now."""
    import logging
    import time

    from fluid.codemode import reflection
    now = time.time() if now is None else now
    log = logging.getLogger(__name__)
    announce = []
    for store in stores():
        try:
            store.reap()
            store.purge_forgotten_evidence()
        except Exception:
            log.exception("One memory store could not be maintained")
        try:
            # Learned facts are saved without a review. With learning off
            # (for the deployment, or by the owner's switch) nothing is
            # saved; what waits expires.
            if _learning_enabled() and learner_enabled():
                drained = reflection.drain_inbox(store, now=now)
                if any(drained.values()):
                    log.info("Saved %d learned facts that waited for review (%d refused by the store)",
                             drained["saved"], drained["refused"])
        except Exception:
            log.exception("One memory store's waiting facts could not be saved")
        try:
            if health_due(store, now):
                state = check_health(store, now=now)
                if state.get("notify"):
                    announce.append((store._facts.owner, store, state))
        except Exception:
            log.exception("One memory store's health check failed")
    return announce


LEGACY_GUIDANCE_MARKER = ".migrated-to-rules"
LEGACY_UNMIGRATED = "unmigrated-guidance.txt"
_LEGACY_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")


def _legacy_guidance_root() -> Path:
    import os
    override = (os.environ.get("FLUID_GUIDANCE_HOME") or "").strip()
    return (Path(override) if override else Path.home()) / ".fluid" / "guidance"


def migrate_legacy_guidance(store=None, root: Path | None = None) -> int:
    """Once per install: the per-model guidance blocks the retired learner
    saved (``<home>/.fluid/guidance/scoped/*.json``) become behaviour rules
    for that model's family, one per bullet or line, so an upgrade keeps
    them. A block the owner edited is kept (protected) like a rule the owner
    saved; an automatic one is learner-tier and can be rewritten or undone.
    Lines that are not valid rules (too long, granting permission) are
    skipped. The files are left in place; a marker stops a second run.
    Returns the number of rules saved."""
    import json
    import logging
    import os

    from fluid.codemode import behavior

    root = root or _legacy_guidance_root()
    scoped = root / "scoped"
    if not scoped.is_dir() or (scoped / LEGACY_GUIDANCE_MARKER).exists():
        return 0
    store = store or store_for_owner("local")
    saved = 0
    skipped: list[str] = []
    learned = sum(1 for m in store.memories() if behavior.is_rule_key(m.key) and not m.protected)
    for path in sorted(scoped.glob("*.json")):
        try:
            record = json.loads(path.read_text("utf-8"))
            content, model = str(record["content"]), str(record["model"])
        except (OSError, ValueError, KeyError, TypeError):
            logging.getLogger(__name__).warning("Skipped unreadable legacy guidance %s", path.name)
            continue
        marker = "s-" + hashlib.sha256(os.fsencode(path.stem.strip().lower())).hexdigest()
        kept = (root / ".manual" / marker).exists()
        family = behavior.family_for(model)
        pieces = [piece for raw in content.splitlines()
                  for line in [_LEGACY_BULLET.sub("", raw).strip()]
                  if line and not line.startswith("#")
                  for piece in _rule_pieces(line, behavior.MAX_RULE_CHARS)]
        for piece in pieces:
            if not kept and learned >= behavior.MAX_LEARNED_RULES:
                break
            try:
                body = behavior.validate_rule(piece)
                store.save_memory(
                    body, scope="global", provenance="user", key=behavior.rule_key(family, body),
                    **({"protected": True} if kept else {"durable": True}),
                    when="When working with the owner (learned behaviour rule)",
                )
            except ValueError as exc:
                if kept:
                    skipped.append(f"[{model}] {piece}  ({exc})")
                continue
            saved += 1
            learned += 0 if kept else 1
    if skipped:
        # What the owner wrote and no rule could hold stays readable beside
        # the old files, and the log names it.
        (scoped / LEGACY_UNMIGRATED).write_text("\n".join(skipped) + "\n", encoding="utf-8")
        logging.getLogger(__name__).warning(
            "%d edited guidance line(s) could not become behaviour rules; see %s",
            len(skipped), scoped / LEGACY_UNMIGRATED)
    (scoped / LEGACY_GUIDANCE_MARKER).write_text(f"{saved}\n", encoding="utf-8")
    return saved


def _rule_pieces(line: str, limit: int) -> list[str]:
    """A guidance line as rule-sized pieces: whole when it fits, otherwise its
    sentences, in order, packed up to ``limit`` characters each. A single
    sentence longer than that stays one (too long) piece."""
    if len(line) <= limit:
        return [line]
    pieces: list[str] = []
    current = ""
    for sentence in re.split(r"(?<=[.!?])\s+", line):
        joined = f"{current} {sentence}".strip()
        if current and len(joined) > limit:
            pieces.append(current)
            current = sentence
        else:
            current = joined
    if current:
        pieces.append(current)
    return pieces


async def maintain_memories():
    """Finite maintenance batches, independent of chat or a learning model."""
    import asyncio
    import logging
    try:
        moved = await asyncio.to_thread(migrate_legacy_guidance)
        if moved:
            logging.getLogger(__name__).info("Moved %d saved guidance lines into behaviour rules", moved)
    except Exception:
        logging.getLogger(__name__).exception("Legacy guidance migration failed")
    while True:
        try:
            for owner, store, state in await asyncio.to_thread(sweep_memories):
                await _announce_health(owner, store, state)
        except Exception:
            logging.getLogger(__name__).exception("Memory maintenance failed")
        await asyncio.sleep(300)

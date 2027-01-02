"""Session reflection: how the memory learner learns in Memory v3 phase 2.

The continuous learner (:mod:`fluid.codemode.continual`) read the journal
every few turns and wrote facts, rules and skills as it went. Reflection
replaces it: a session is read once, when it settles or goes quiet, in at
most one model call, and only when the session gave a reason to.

- **When.** :meth:`Synthesizer.drain` runs when the chat's engine closes:
  the chat pool evicts an idle engine (minutes after the last turn), the
  chat is settled, archived or deleted, or the worker shuts down. A chat
  reopened later gets a new engine, and its next close reflects only the
  turns after the ones already reflected (:class:`ReflectionState`).
- **Whether.** :func:`gate` is deterministic and makes no call: the new
  part of the session needs a correction or frustration from the user, an
  explicit "remember this", or friction that repeated. A session without one
  is logged as skipped with its reason.
- **What it reads.** The session's own user turns, the assistant's replies,
  its friction records and the facts and rules in scope; never the tool
  stream. Bounded by :data:`REFLECTION_INPUT_CHARS` (about 7k tokens).
- **Where it goes.** Nothing waits for the owner. A rule or a preference
  quoting the owner's words is saved at once as a learned behaviour rule
  (agent tier, undone on Settings > Memory). Every other
  fact is saved at once as an agent-saved fact (:func:`promote`, the
  ``automatic`` save: it never rewrites a fact the owner saved or one two
  workers dispute, and the agent tier's own capacity rule archives the least
  used fact when it is full). The owner can edit or delete either on
  Settings > Memory, and never has to.
- **The review inbox older builds kept.** Before this, a fact waited in
  :class:`ProposalInbox` until the owner accepted it and expired after 14
  days. :func:`drain_inbox` (memory maintenance) saves what is still waiting
  there, on any worker. A proposal the owner dismissed stays dismissed: the
  same fact is never saved by a later reflection.

The worker-wide rollback switch ``FLUID_MEMORY_LEARNER=continuous`` brings
back the continuous learner (skills and consolidation; phase 3a removed its
when-line backfill, conflict review and workflow proposals). A later phase
deletes it.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import time
import weakref
from collections import Counter
from contextlib import asynccontextmanager, contextmanager, suppress
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterable, Iterator

from fluid.codemode import echoes, standing
from fluid.context.screening import redact_secrets

LEARNER_SWITCH = "FLUID_MEMORY_LEARNER"
CONTINUOUS = "continuous"
REFLECTION = "reflection"

#: Journal kinds reflection reads. Tool calls and code cells are left out.
CONVERSATION_KINDS = ("user", "assistant", "remember", "friction")
#: Journal ``kind`` for the text that started a turn and that the user did not
#: write: another agent's brief or message, a finished task, a wake, a card the
#: app composed. Its own kind, never a flag on ``user``: every reader of
#: ``user`` lines takes them as the user's word, so one that does not know this
#: kind leaves the line out instead of learning an agent's prompt as the user's.
PROMPT_KIND = "prompt"
#: What a Forget leaves of an unread message of the owner's: read once for what
#: it gives or limits (fluid.codemode.standing), never learned from.
OWNER_KIND = "owner_words"
#: ``by`` of a ``user`` line whose words the host said the user wrote.
OWNER = "owner"


def owner_wrote(entry: dict) -> bool:
    """Whether ``entry`` is known to hold the user's own words. Builds before
    the stamp journaled every message that started a turn as ``user``, another
    agent's brief included: such a line is context, never a quote's proof."""
    kind = entry.get("kind")
    return kind == "remember" or (kind == "user" and entry.get("by") == OWNER)
#: The whole reflection prompt, memory and rules included (about 9k tokens).
REFLECTION_INPUT_CHARS = 36_000
USER_TURN_CHARS = 2_000
ASSISTANT_TURN_CHARS = 800
FRICTION_CHARS = 300
#: Facts one reflection may save.
MAX_FACTS_PER_PASS = 5
#: A (signal, tool) friction pair seen this often in one session repeated.
REPEATED_FRICTION = 2

PROPOSAL_FILE = "proposals.json"
REMOTE_PROPOSAL_FILE = "proposals.remote.json"
STATE_FILE = ".reflection-state.json"
PROPOSAL_LOCK = ".proposals"
STATE_LOCK = ".reflection-state"
PROPOSAL_TTL_SECONDS = 14 * 86400
MAX_PROPOSALS = 100
MAX_PROPOSAL_CHARS = 500
#: A hard bound on the reflection state. Sessions leave it when their last
#: journal line is reaped (:meth:`ReflectionState.prune`), so it is only
#: reached by a journal holding more sessions than this.
MAX_STATE_SESSIONS = 5_000
#: Proposals one maintenance sweep saves from the review inbox of older builds.
DRAIN_PER_SWEEP = 25
#: How long a writer waits for another process holding the inbox or the
#: reflection state. Writes take milliseconds; this only bites when stuck.
LOCK_WAIT_SECONDS = 5.0
#: How long a close waits for an earlier close of the same chat to finish
#: reflecting on this worker before it is skipped as busy (and retried at the
#: chat's next close). Other chats never wait for it.
REFLECTION_WAIT_SECONDS = 60.0

OWNER_PREFERENCE = "owner_preference"
OWNER_FACT = "owner_fact"
PROJECT = "project"
PROPOSAL_KINDS = (OWNER_PREFERENCE, OWNER_FACT, PROJECT)
OPEN, ACCEPTED, DISMISSED = "open", "accepted", "dismissed"
DECISIONS = (ACCEPTED, DISMISSED)
_DEFAULT_WHEN = {
    OWNER_PREFERENCE: "When working with the owner (learned preference)",
    OWNER_FACT: "When working with the owner",
    PROJECT: "When working in this project",
}


class InboxBusy(OSError):
    """Another writer held the inbox or the reflection state for the whole
    wait. Nothing was written."""


class ProposalDecided(LookupError):
    """The proposal was accepted, dismissed or expired before this decision."""


def learner_mode() -> str:
    """``continuous`` when the worker's ``FLUID_MEMORY_LEARNER`` says so (a
    temporary rollback switch, read on every call), else ``reflection``."""
    raw = os.environ.get(LEARNER_SWITCH, "").strip().lower()
    return CONTINUOUS if raw == CONTINUOUS else REFLECTION


def reflection_mode() -> bool:
    return learner_mode() == REFLECTION


# ── the gate ───────────────────────────────────────────────────────────────
_CODE_RE = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)
_REMEMBER_RE = re.compile(
    r"\b(?:remember\s+(?:this|that|it|to)|don'?t\s+forget|do\s+not\s+forget"
    r"|keep\s+(?:(?:this|that|it)\s+)?in\s+mind|make\s+a\s+note|note\s+(?:this|that)\s+(?:down|for)"
    r"|for\s+future\s+reference)\b",
    re.IGNORECASE,
)
_CORRECTION_RE = re.compile(
    r"(?:^\s*(?:no|nope|wrong|not\s+that)\b[,.!\s]"
    r"|\b(?:don'?t|do\s+not|stop|instead|rather\s+than|i\s+prefer|i(?:\s+would|'d)\s+(?:prefer|rather)"
    r"|from\s+now\s+on|going\s+forward|next\s+time|in\s+(?:the\s+)?future|you\s+should\s+have"
    r"|i\s+meant|that'?s\s+not\s+(?:right|it|what))\b)",
    re.IGNORECASE,
)


def _user_text(entry: dict) -> str:
    return _CODE_RE.sub(" ", str(entry.get("text") or ""))[:4_000]


def actionable_user_entry(entry: Any, *, replied: bool = False) -> str | None:
    """Why :func:`gate` would act on this user line, or None: ``frustration``
    (a turn stamped as frustrated), ``remember`` (a request to remember) or,
    only when ``replied`` (an assistant reply of the same chat comes before
    it, as the gate requires) or sent while the agent worked, ``correction``.
    The journal's backlog reap drops these lines last
    (``skills.journal_drop_tier``)."""
    if not isinstance(entry, dict) or entry.get("kind") != "user":
        return None
    if entry.get("frustration"):
        return "frustration"
    if _REMEMBER_RE.search(_user_text(entry)):
        return "remember"
    if (replied or entry.get("mid_turn")) and reads_as_correction(entry):
        return "correction"
    return None


def reads_as_correction(entry: Any) -> bool:
    """A user line that corrects or redirects the agent, whatever else it
    says; :func:`gate` counts it only after a reply."""
    return (isinstance(entry, dict) and entry.get("kind") == "user"
            and bool(_CORRECTION_RE.search(_user_text(entry))))


def gate(entries: Iterable[dict], *, continued: bool = False) -> list[str]:
    """Why a session is worth one reflection call, or ``[]`` when it is not.

    ``frustration``: a user turn the journal stamped as frustrated
    (behavior.frustration_signal). ``correction``: a user turn that corrects
    or redirects the agent; only a turn after an assistant reply, or one sent
    while the agent was working, counts, so a first request that says "don't
    touch the tests" is not a correction. Text the owner did not write
    (journal.PROMPT_KIND: an agent's brief, a finished task) never counts.
    ``remember``: the user asked for something to be remembered.
    ``friction``: the same harness friction (signal and tool) twice or more,
    or a failure streak. No model is called to decide. ``continued``: the
    entries continue a session reflected before (its last reply came first)."""
    signals: list[str] = []
    friction: Counter = Counter()
    replied = continued
    for entry in entries:
        kind = entry.get("kind")
        if kind == "assistant":
            replied = True
        elif kind == "user":
            text = _user_text(entry)
            if entry.get("frustration") and "frustration" not in signals:
                signals.append("frustration")
            if ((replied or entry.get("mid_turn")) and _CORRECTION_RE.search(text)
                    and "correction" not in signals):
                signals.append("correction")
            if _REMEMBER_RE.search(text) and "remember" not in signals:
                signals.append("remember")
        elif kind == "friction":
            signal = str(entry.get("signal") or "")
            friction[(signal, str(entry.get("name") or ""))] += 1
            if signal == "error_streak":
                friction[(signal, "*streak*")] += REPEATED_FRICTION
    if any(count >= REPEATED_FRICTION for count in friction.values()):
        signals.append("friction")
    return signals


# ── small file helpers ──────────────────────────────────────────────────────
def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_json(path: Path, value: Any) -> None:
    from fluid.codemode.skills import atomic_write_text

    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, sort_keys=True))


@contextmanager
def _locked(root: Path, name: str) -> Iterator[None]:
    """Hold ``root/name``'s advisory lock inside the block, or raise
    :class:`InboxBusy` without entering it: a writer that could not take the
    lock never writes."""
    from fluid.codemode.skills import journal_lock

    Path(root).mkdir(parents=True, exist_ok=True)
    with journal_lock(Path(root) / name, wait=LOCK_WAIT_SECONDS) as held:
        if not held:
            raise InboxBusy(f"{name.lstrip('.')} is held by another writer; nothing was written")
        yield


def _float(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


# ── which sessions were reflected ───────────────────────────────────────────
class ReflectionState:
    """How far each session was reflected (the newest journal ``ts`` read),
    so a session that settles again is reflected only on its new part.
    Bounded to the newest :data:`MAX_STATE_SESSIONS` sessions."""

    def __init__(self, root: Path):
        self.path = Path(root) / STATE_FILE

    def _sessions(self) -> dict[str, dict]:
        doc = _read_json(self.path)
        sessions = doc.get("sessions") if isinstance(doc, dict) else None
        return sessions if isinstance(sessions, dict) else {}

    def through(self, session: str) -> float:
        row = self._sessions().get(session)
        return _float(row.get("through")) if isinstance(row, dict) else 0.0

    def all_through(self) -> dict[str, float]:
        return {sid: _float(row.get("through")) for sid, row in self._sessions().items()
                if isinstance(row, dict)}

    def mark(self, session: str, through: float, *, now: float | None = None) -> None:
        """Record ``session`` as reflected through ``through``. InboxBusy
        (nothing written) when another process held the state."""
        with _locked(self.path.parent, STATE_LOCK):
            sessions = self._sessions()
            sessions[session] = {"through": float(through), "at": float(now or time.time())}  # and no "heard"
            if len(sessions) > MAX_STATE_SESSIONS:
                newest = sorted(sessions.items(), key=lambda kv: -_float(kv[1].get("at")))
                sessions = dict(newest[:MAX_STATE_SESSIONS])
            _write_json(self.path, {"schema": 1, "sessions": sessions})

    def all_heard(self) -> dict[str, list[str]]:
        """By chat, the unread lines already kept as standing permissions and
        limits (``standing.line_id``): by a pass that could not finish, or by
        another chat's (``standing.unread``)."""
        return {sid: [x for x in row["heard"] if isinstance(x, str)] for sid, row in self._sessions().items()
                if isinstance(row, dict) and isinstance(row.get("heard"), list)}

    def hear(self, lines: list[dict]) -> None:
        if not lines:
            return
        with _locked(self.path.parent, STATE_LOCK):
            sessions = self._sessions()
            for line in lines:
                sid = str(line.get("session"))
                row = sessions.get(sid)
                row = row if isinstance(row, dict) else {"through": 0.0}
                sessions[sid] = {**row, "at": time.time(), "heard": [*(row.get("heard") or []), standing.line_id(line)]}
            _write_json(self.path, {"schema": 1, "sessions": sessions})

    def prune(self, present: set[str]) -> None:
        """Forget sessions with no line left in the journal: nothing of
        theirs can be read twice. A session still in the journal keeps its
        mark however many newer sessions there are; without it, its lines
        would count as never reflected, hold the journal cursor in place
        and be reflected again. InboxBusy when another process held the
        state (the next reflection prunes)."""
        if all(sid in present for sid in self._sessions()):
            return
        with _locked(self.path.parent, STATE_LOCK):
            sessions = self._sessions()
            kept = {sid: row for sid, row in sessions.items() if sid in present}
            if len(kept) != len(sessions):
                _write_json(self.path, {"schema": 1, "sessions": kept})


# ── the proposal inbox ──────────────────────────────────────────────────────
def normalize(text: str) -> str:
    """``text`` compared as a proposal: case, spacing and punctuation aside,
    every word kept in order ("do not" stays apart from "do")."""
    return " ".join(re.sub(r"[\W_]+", " ", str(text or "").casefold()).split())


def proposal_id(kind: str, scope: str, text: str) -> str:
    basis = f"{kind}|{scope}|{normalize(text)}"
    return "p" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:15]


def _valid_item(item: Any) -> bool:
    return (isinstance(item, dict) and isinstance(item.get("id"), str)
            and item.get("kind") in PROPOSAL_KINDS and isinstance(item.get("text"), str)
            and isinstance(item.get("sessions"), list))


def _clean_decisions(raw: Any) -> dict[str, dict]:
    out: dict[str, dict] = {}
    if isinstance(raw, dict):
        for pid, row in raw.items():
            if isinstance(pid, str) and isinstance(row, dict) and row.get("status") in DECISIONS:
                kept = {"status": row["status"], "at": _float(row.get("at"))}
                if isinstance(row.get("fact_id"), str):
                    kept["fact_id"] = row["fact_id"]
                out[pid] = kept
    return out


def _parse(doc: Any) -> tuple[list[dict], dict[str, dict]]:
    """(proposals, decisions) from one worker's inbox document. A list is
    proposals alone; a decided row of the first format is a decision."""
    if isinstance(doc, list):
        items, decisions = doc, {}
    elif isinstance(doc, dict):
        items, decisions = doc.get("proposals"), _clean_decisions(doc.get("decisions"))
    else:
        return [], {}
    rows: list[dict] = []
    for item in items if isinstance(items, list) else []:
        if not _valid_item(item):
            continue
        if item.get("status") in DECISIONS:
            decisions.setdefault(item["id"], {"status": item["status"],
                                              "at": _float(item.get("decided_at"))})
        else:
            rows.append(item)
    return rows, decisions


def _live(rows: Iterable[dict], now: float) -> list[dict]:
    """Rows that have not expired. An expired row is gone before any lookup
    or merge, so the same proposal later starts a fresh 14 days."""
    return [r for r in rows if _float(r.get("expires_at")) > now]


class ProposalInbox:
    """The review inbox of older builds, kept in the owner's store directory,
    outside the fact store. Nothing is added to it any more: reflection saves
    a fact directly, and :func:`drain_inbox` saves what was still waiting.

    ``proposals.json`` holds this worker's open proposals and every decision
    made on any worker. Decisions are kept for good (an id, a status and a
    time each): a dismissed proposal is never saved by a later reflection,
    and an accepted one is saved once. ``proposals.remote.json`` holds what
    other workers published (app.network.memory_records), so a worker still
    on an older build has its proposals saved by an updated one."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.path = self.root / PROPOSAL_FILE
        self.remote_path = self.root / REMOTE_PROPOSAL_FILE

    # storage
    def _local(self) -> tuple[list[dict], dict[str, dict]]:
        return _parse(_read_json(self.path))

    def _remote(self) -> dict[str, tuple[list[dict], dict[str, dict]]]:
        doc = _read_json(self.remote_path)
        devices = doc.get("devices") if isinstance(doc, dict) else None
        if not isinstance(devices, dict):
            return {}
        return {str(device): _parse(value) for device, value in devices.items()}

    def _save(self, rows: list[dict], decisions: dict[str, dict], now: float) -> None:
        kept = [r for r in _live(rows, now) if r["id"] not in decisions]
        kept.sort(key=lambda r: -_float(r.get("updated_at") or r.get("created_at")))
        _write_json(self.path, {"schema": 2, "proposals": kept[:MAX_PROPOSALS],
                                "decisions": decisions})

    def _announce(self) -> None:
        """Tell the host this worker's proposals changed (it republishes
        them; see app.network.memory_records). After the lock is released."""
        from fluid.codemode import transactions

        transactions.committed_change(self.path)

    def export(self, now: float | None = None) -> dict:
        """This worker's open proposals and its decisions, for replication."""
        now = now or time.time()
        rows, decisions = self._local()
        return {"proposals": [r for r in _live(rows, now) if r["id"] not in decisions],
                "decisions": decisions}

    def apply_remote(self, device: str, items: list[dict] | None,
                     decisions: dict | None = None, *, now: float | None = None) -> None:
        """Keep another worker's published proposals and decisions (None:
        it has none left). Its decisions are also kept here for good, so a
        dismissal outlives that worker's record. Under the inbox lock, like
        every local decision."""
        now = now or time.time()
        rows, theirs = _parse({"proposals": items or [], "decisions": decisions or {}})
        with _locked(self.root, PROPOSAL_LOCK):
            doc = _read_json(self.remote_path)
            devices = doc.get("devices") if isinstance(doc, dict) else None
            devices = devices if isinstance(devices, dict) else {}
            if rows or theirs:
                devices[str(device)] = {"proposals": rows[:MAX_PROPOSALS], "decisions": theirs}
            else:
                devices.pop(str(device), None)
            _write_json(self.remote_path, {"schema": 2, "devices": devices})
            local_rows, mine = self._local()
            adopted = {pid: row for pid, row in theirs.items() if pid not in mine}
            if adopted:
                self._save(local_rows, {**mine, **adopted}, now)

    # the merged view
    def _decisions(self) -> dict[str, dict]:
        """Every decision on any worker; the earliest one wins."""
        out: dict[str, dict] = {}
        sources = [self._local()[1]] + [d for _, d in self._remote().values()]
        for decisions in sources:
            for pid, row in decisions.items():
                if pid not in out or row["at"] < out[pid]["at"]:
                    out[pid] = row
        return out

    def _merged(self, now: float) -> tuple[dict[str, dict], dict[str, dict]]:
        """(open proposals by id, decisions) over this worker and the others.
        An open proposal joins its sessions across workers and expires at the
        latest; expired and decided ones are left out."""
        decisions = self._decisions()
        merged: dict[str, dict] = {}
        sources = [("local", self._local()[0])] + [(d, rows) for d, (rows, _) in self._remote().items()]
        for origin, rows in sources:
            for item in _live(rows, now):
                if item["id"] in decisions:
                    continue
                row = merged.get(item["id"])
                if row is None:
                    row = merged[item["id"]] = {**item, "sessions": [], "origins": [],
                                                "status": OPEN, "expires_at": 0.0}
                for sid in item.get("sessions") or []:
                    if isinstance(sid, str) and sid not in row["sessions"]:
                        row["sessions"].append(sid)
                row["origins"].append(origin)
                row["expires_at"] = max(_float(row["expires_at"]), _float(item.get("expires_at")))
                row["created_at"] = min(_float(row.get("created_at")) or now,
                                        _float(item.get("created_at")) or now)
                if not row.get("quote") and item.get("quote"):
                    row["quote"] = item["quote"]
        return merged, decisions

    def _ever_listed(self, pid: str) -> bool:
        """True when ``pid`` is in any worker's file, expired rows included."""
        sources = [self._local()[0]] + [rows for rows, _ in self._remote().values()]
        return any(r["id"] == pid for rows in sources for r in rows)

    def open(self, now: float | None = None) -> list[dict]:
        """Open, unexpired proposals, newest first."""
        rows = list(self._merged(now or time.time())[0].values())
        rows.sort(key=lambda r: -_float(r.get("updated_at") or r.get("created_at")))
        return rows

    def get(self, pid: str, now: float | None = None) -> dict | None:
        return self._merged(now or time.time())[0].get(pid)

    def decision(self, pid: str) -> dict | None:
        return self._decisions().get(pid)

    # writes
    def dismiss(self, pid: str, *, now: float | None = None) -> dict:
        """Dismiss an open proposal for good. KeyError when it is unknown,
        :class:`ProposalDecided` when it was decided or expired first."""
        row, _ = self._decide(pid, DISMISSED, None, now)
        return row

    def accept(self, pid: str, save: Callable[[dict], Any], *,
               now: float | None = None) -> tuple[dict, Any]:
        """Accept an open proposal: under the inbox lock it must still be
        open, ``save(row)`` saves the fact, then the decision is recorded.
        Only the winning decision saves. KeyError when the proposal is
        unknown, :class:`ProposalDecided` when it was decided or expired
        first; ``save``'s own errors leave the proposal open."""
        return self._decide(pid, ACCEPTED, save, now)

    def _decide(self, pid: str, status: str, save: Callable[[dict], Any] | None,
                now: float | None) -> tuple[dict, Any]:
        now = now or time.time()
        with _locked(self.root, PROPOSAL_LOCK):
            merged, decisions = self._merged(now)
            row = merged.get(pid)
            if row is None:
                if pid in decisions or self._ever_listed(pid):
                    raise ProposalDecided(pid)
                raise KeyError(pid)
            saved = save(row) if save is not None else None
            rows, mine = self._local()
            record: dict[str, Any] = {"status": status, "at": now}
            fact_id = getattr(saved, "id", None)
            if isinstance(fact_id, str):
                record["fact_id"] = fact_id
            mine[pid] = record
            self._save([r for r in rows if r["id"] != pid], mine, now)
        self._announce()
        return {**row, "status": status}, saved


def promote(store: Any, proposal: dict, *, automatic: bool) -> Any:
    """Save ``proposal`` as an agent-saved fact (durable tier). Its evidence
    is a chat, so provenance is ``session`` even when it carries a quote:
    ``user`` is for what the owner saved or said themselves.

    ``automatic`` is every save now: nobody reviews the fact first, so one
    that reads as an instruction to the agent or grants a permission is
    refused (ValueError), as a learned rule would be. The check covers
    every part a later prompt shows: the text, its when-line and its
    summary."""
    from fluid.codemode import behavior, facts
    from fluid.context.screening import screen_findings

    shown = [part for part in (proposal["text"], proposal.get("when"), proposal.get("summary")) if part]
    if automatic and any(screen_findings(part) or behavior.grants_permission(part) for part in shown):
        raise ValueError("a learned fact may not instruct the agent or grant a permission")
    when = proposal.get("when") or _DEFAULT_WHEN.get(proposal.get("kind"), _DEFAULT_WHEN[OWNER_FACT])
    try:
        when = facts.validate_when(when)
    except ValueError:
        when = _DEFAULT_WHEN[OWNER_FACT]
    # An act-time rule's index line, when the reflection gave one; a summary
    # that no longer passes the screen is dropped and the derived line applies.
    try:
        summary = facts.validate_summary(proposal["summary"]) if proposal.get("summary") else None
    except ValueError:
        summary = None
    return store.save_memory(
        proposal["text"], scope=proposal.get("scope") or "global", provenance="session",
        durable=True, source_session=(proposal.get("sessions") or [None])[0],
        when=when, automatic=automatic, **({"summary": summary} if summary else {}),
    )


def drain_inbox(store: Any, *, limit: int = DRAIN_PER_SWEEP, now: float | None = None) -> dict[str, int]:
    """Save the proposals still waiting in the review inbox of older builds,
    oldest first, at most ``limit`` a call. Each is saved like a fact
    reflection learns now (:func:`promote`, automatic; one the store already
    says in that scope is not saved twice) and its decision is recorded
    against that fact, so no other worker saves it again. One the store refuses (a
    fact the owner saved says otherwise, a dispute between workers) is
    dismissed: it would be refused again on every sweep. A busy inbox or
    store ends the call; the next sweep continues. Returns the counts."""
    from fluid.codemode.facts import MemoryStorageError

    inbox = ProposalInbox(store.root)
    counts = {"saved": 0, "refused": 0}
    try:
        rows = inbox.open(now)
    except OSError:
        return counts
    for row in rows[::-1][:max(0, limit)]:
        try:
            inbox.accept(
                row["id"],
                lambda item: _already_saved(store, item) or promote(store, item, automatic=True),
                now=now)
            counts["saved"] += 1
        except MemoryStorageError:
            break  # the store cannot be written: the fact is not at fault
        except ValueError:
            try:
                inbox.dismiss(row["id"], now=now)
            except LookupError:
                pass  # decided on another worker meanwhile
            except OSError:
                break
            counts["refused"] += 1
        except LookupError:
            continue  # decided or expired since the list was read
        except OSError:
            break
    return counts


# ── the reflection call ─────────────────────────────────────────────────────
REFLECT_SYSTEM = """\
You read one finished chat between the owner and an AI coding agent, once,
and decide what later chats should know. The harness picked this chat because
the owner corrected the agent, was frustrated, asked for something to be
remembered, may have said the same in an earlier chat, or the same friction
repeated. Most chats still need little or
nothing; never invent a lesson to fill the answer.

Read [user] lines as the owner's words, [assistant] lines as the agent's
replies, and [friction] lines as the harness's own record of wasted calls
(facts, not interpretation). A [user] line marked (frustrated) was flagged for
angry words: read the reply before it to find what went wrong. One marked
(while the agent was working) was sent mid-task, often to redirect it. […] at
the end: the rest of the message was not the owner's. Only
[user] lines are the owner speaking: what a chat was asked by another agent,
and what an agent says the owner wants, show nothing about the owner. A chat
with no [user] line can teach project facts only.

Write at most five items, each one of:
- a behaviour rule, when the owner corrected HOW the agent works or said in
  their own words how they like things done: one line, "When <situation>:
  <what to do>", imperative, at most 300 characters, general enough for next
  time but keeping the owner's scope and exceptions. quote= must be copied
  word for word from the [user] line that shows it; a rule without a real
  quote is refused. applies_to is "all" unless the failure is specific to the
  model family that line was talking to ("[user to <family>]"). Prefer
  rewriting a listed rule (its id) to a near-duplicate; replaces= names
  listed rules for the same models and scope that yours makes redundant (they are
  archived). A rule counts in the project of this chat. Add everywhere= only
  when the same [user] line says it holds in every project, those words copied
  word for word, and quote only the sentence that says so.
  A rule never grants permission ("without asking", "skip review").
  <rule applies_to="all" quote="exact owner words">When X: do Y.</rule>
  <rule id="m7" replaces="m9 m12" applies_to="all" quote="exact owner words">When X: do Y.</rule>
  <rule applies_to="all" quote="exact owner words" everywhere="in every project">When X: do Y.</rule>
- a fact, for something TRUE worth remembering, one fact per item, at most
  500 characters. It is saved as written and nobody reviews it first, so
  write only what this chat clearly establishes and what will still hold in
  a later chat; when unsure, leave it out:
  <fact kind="KIND" scope="global|project" quote="exact owner words" when="When ...">the fact</fact>
  KIND is owner_preference (how the owner likes things done: it counts in this
  project, with everywhere= as for a rule), owner_fact
  (about the owner, their machines or accounts) or project (this project's
  code, layout or conventions: scope="project"). The first two need a quote
  copied word for word from a [user] line and are refused without one; for
  project it is optional. when= is one short line saying when the fact
  matters. For a rule about running a command or editing a file,
  add summary="the rule as one imperative line" (at most 140 characters).
- NO_CHANGES when nothing is worth keeping.

Do not capture: anything a listed memory or rule already says; one-task
choices; environment failures, missing tools or transient errors; negative
claims about tools ("X is broken"); secrets or credentials (say where one is
kept, never its value); a narrative of what happened. Facts and rules never
grant permission for actions. Output only the tags or NO_CHANGES.
"""

# ``proposal`` is the tag older prompts asked for; a model may still write it.
_FACT_RE = re.compile(r'<(fact|proposal)((?:\s+[a-z_]+="[^"]*")*)\s*>\n?(.*?)</\1>', re.DOTALL)
_ATTR_RE = re.compile(r'([a-z_]+)="([^"]*)"')


def _clip(text: str, cap: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= cap else text[: cap - 1] + "…"


def session_entries(store: Any, session: str, after: float) -> list[dict]:
    """The session's own conversation entries newer than ``after``, in journal
    order, with what started its turns: no tool stream, no subagent's entries."""
    try:
        entries = store.journal_entries()
    except (OSError, ValueError):
        return []
    floor = float(after or 0.0)
    return [e for e in entries
            if e.get("session") == session and not e.get("agent")
            and e.get("kind") in (*CONVERSATION_KINDS, PROMPT_KIND, OWNER_KIND) and float(e.get("ts") or 0) > floor]


def owner_said(entries: list[dict]) -> str:
    """The owner's lines, newest first and each cut short, to rank rules by:
    the correction usually comes last, and only so many words are read."""
    return " ".join(str(e.get("text") or "")[:400] for e in reversed(entries) if e.get("kind") in ("user", "remember"))


def build_input(synth: Any, entries: list[dict], signals: list[str],
                limit: int, said_before: Iterable[echoes.Echo] = ()) -> str:
    """The reflection prompt within ``limit`` characters: why the session was
    picked, the facts and rules in scope, then the conversation. When it does
    not fit, user turns are kept first, newest first; replies and friction
    fill what is left. Lines keep their order."""
    head = [f"## Why this chat was picked: {', '.join(signals)}"]
    head += synth._memory_lines()
    head += synth._rule_lines(owner_said(entries))
    head += _brief_lines(entries)
    head += echoes.lines_for(list(said_before))
    entries = [e for e in entries if e.get("kind") != PROMPT_KIND]
    head_text = "\n".join(head)
    room = max(2_000, min(limit, REFLECTION_INPUT_CHARS) - len(head_text) - 200)
    caps = {"user": USER_TURN_CHARS, "remember": USER_TURN_CHARS,
            "assistant": ASSISTANT_TURN_CHARS, "friction": FRICTION_CHARS}
    rendered: list[str] = []
    for entry in entries:
        line = " ".join(synth._render_entry({**entry, "text": _clip(entry.get("text"), caps[entry["kind"]])}, 0))
        rendered.append(line)
    chosen: set[int] = set()
    for first_pass in (True, False):
        for i in range(len(entries) - 1, -1, -1):
            if i in chosen or (entries[i].get("kind") in ("user", "remember")) != first_pass:
                continue
            cost = len(rendered[i]) + 1
            if cost <= room:
                chosen.add(i)
                room -= cost
    body = [rendered[i] for i in sorted(chosen)]
    omitted = len(entries) - len(chosen)
    if omitted:
        body.insert(0, f"({omitted} earlier lines of this chat left out for length)")
    return head_text + "\n\n## This chat\n" + "\n".join(body)


def _brief_lines(entries: list[dict]) -> list[str]:
    """What a chat the owner did not write in was asked to do in ``entries``,
    labelled as not theirs: a subagent's replies say little without its
    brief. Nothing when the owner's own lines are among them."""
    if any(e.get("kind") in ("user", "remember") for e in entries):
        return []
    brief = next((e for e in entries if e.get("kind") == PROMPT_KIND), None)
    if brief is None:
        return []
    return ["", "## What this chat was asked (written by another agent or the app, not the owner)",
            _clip(redact_secrets(str(brief.get("text") or "")), ASSISTANT_TURN_CHARS)]


def _preference_rule(body: str, when: str | None) -> str:
    """A quoted preference as a behaviour rule: "When <situation>: <it>"."""
    if re.match(r"(?i)when\b[^:]{1,200}:", body):
        return body
    situation = (when or "").strip().rstrip(".:")
    if not re.match(r"(?i)when\b", situation):
        situation = "When working with the owner"
    return f"{situation}: {body}"


def _wording(text: str) -> str:
    """``text`` as compared with a saved fact: case, spacing and a closing
    period aside. Punctuation inside the text stays, unlike
    :func:`normalize`: ``config/debug.yaml`` and ``config-debug.yaml`` are
    two facts."""
    return " ".join(str(text or "").casefold().split()).rstrip(" .")


def _already_saved(store: Any, row: dict) -> Any:
    """The fact that already says ``row`` in its scope, or None: two chats
    that teach the same thing leave one fact."""
    same = _wording(row["text"])
    scope = row.get("scope") or "global"
    for memory in store.memories():
        if memory.counts_in == scope and _wording(memory.text) == same:
            return memory
    return None


def _save_fact(store: Any, inbox: ProposalInbox, row: dict) -> tuple[Any, bool]:
    """Save one learned fact. ``(fact, new)``: ``new`` is False when the
    store already says it in that scope (:func:`_already_saved`).
    ``(None, False)`` when the owner dismissed this very fact in the review
    inbox of an older build: it stays unsaved."""
    decided = inbox.decision(row["id"])
    if decided is not None and decided.get("status") == DISMISSED:
        return None, False
    existing = _already_saved(store, row)
    if existing is not None:
        return existing, False
    known = {memory.id for memory in store.memories()}
    saved = promote(store, row, automatic=True)
    return saved, saved.id not in known


async def apply_output(synth: Any, text: str, entries: list[dict], session: str,
                       inbox: ProposalInbox, errors: list[str]) -> tuple[list[str], dict[str, int]]:
    """Save the rules (a quoted preference is one too) through the learner's
    behaviour-rule checks, and every other fact as an agent-saved fact.
    Nothing waits for the owner: what the checks refuse is logged and
    dropped. Returns the change names and counts by outcome. Saves run in a
    worker thread: waiting on a store lock never blocks the event loop."""
    from fluid.codemode import behavior, facts

    store = synth._store
    written: set[str] = set()  # by this chat: none of it makes room for the rest
    changed = list(synth._apply_rules(text, entries, errors, written))
    # A rule write also names the rules it archived ("merged-rule:<id>",
    # "retired-rule:<id>"); only the rules count as rules.
    counts = {"rules": sum(c.startswith("rule:") for c in changed), "facts": 0}
    for match in list(_FACT_RE.finditer(text or ""))[:MAX_FACTS_PER_PASS]:
        attrs = dict(_ATTR_RE.findall(match.group(2) or ""))
        kind = attrs.get("kind", "")
        label = f"fact {match.group(3)[:30]!r}"
        if kind not in PROPOSAL_KINDS:
            errors.append(f"{label}: kind must be one of {', '.join(PROPOSAL_KINDS)}")
            continue
        try:
            body = facts.validate_text(" ".join(match.group(3).split()))
        except ValueError as exc:
            errors.append(f"{label}: {exc}")
            continue
        if len(body) > MAX_PROPOSAL_CHARS:
            errors.append(f"{label}: longer than {MAX_PROPOSAL_CHARS} characters")
            continue
        when = attrs.get("when") or None
        if when:
            try:
                when = facts.validate_when(when)
            except ValueError:
                when = None
        summary = attrs.get("summary") or None
        if summary:
            try:
                summary = facts.validate_summary(summary) or None
            except ValueError:
                summary = None
        quote = attrs.get("quote") or None
        if quote and not behavior.quote_in_user_text(quote, entries):
            quote = None
        if kind != PROJECT and not quote:
            # Only the owner's own words say what the owner wants or is. A
            # subagent's chat holds another agent's brief and its replies:
            # read as the owner's, they became most of the learned rules.
            errors.append(f"{label}: {kind} needs a quote from a [user] line")
            continue
        scope_attr = attrs.get("scope") or ("project" if kind == PROJECT else "global")
        if kind == OWNER_PREFERENCE and quote and "<" not in body:
            # The owner said it: a behaviour rule, with the same
            # quote, permission, injection, scope and cap checks as any rule.
            # One those checks refuse is saved as a fact instead.
            tag = (f'<rule applies_to="all" scope="{scope_attr}" quote="{quote}" '
                   f'everywhere="{attrs.get("everywhere") or ""}">'
                   f"{_preference_rule(body, when)}</rule>")
            refused: list[str] = []
            rules = synth._apply_rules(tag, entries, refused, written)
            if rules:
                changed.extend(rules)
                counts["rules"] += sum(c.startswith("rule:") for c in rules)
                continue
            errors.extend(f"{label}: {reason}" for reason in refused)
            if any(behavior.ALREADY_SAID in reason for reason in refused):
                continue  # the owner's own rule says it: nothing to save
        scope = (synth._lesson_scope(attrs, entries) if kind == OWNER_PREFERENCE
                 else synth._resolve_scope(scope_attr) or "global")
        row = {"id": proposal_id(kind, scope, body), "kind": kind, "text": body, "scope": scope,
               "sessions": [session], "quote": quote, "when": when,
               **({"summary": summary} if summary else {})}
        try:
            saved, new = await asyncio.to_thread(_save_fact, store, inbox, row)
        except (OSError, facts.MemoryStorageError) as exc:
            # Storage, not the fact (a busy lock is one): the turns stay
            # unreflected so the chat's next close pays for them again.
            errors.append(f"{label}: not saved ({exc})")
            counts["unsaved"] = counts.get("unsaved", 0) + 1
            continue
        except ValueError as exc:
            errors.append(f"{label}: {exc}")
            continue
        if not new:
            continue  # dismissed by the owner before, or the store already says it
        changed.append(f"memory:{saved.id}")
        counts["facts"] += 1
    return changed, counts


def unreflected(entry: Any, through: dict[str, float]) -> bool:
    """Whether reflection still has to read this journal line: a chat's own
    conversation line newer than the chat's watermark (``through`` is
    :meth:`ReflectionState.all_through`). The tool stream, subagent lines,
    unstamped lines and everything already reflected are never read again."""
    if not isinstance(entry, dict):
        return False
    session = entry.get("session")
    return bool(entry.get("kind") in (*CONVERSATION_KINDS, OWNER_KIND) and session and not entry.get("agent")
                and _float(entry.get("ts")) > through.get(str(session), -1.0))


def advance_cursor(store: Any, state: ReflectionState) -> None:
    """Move the learner's journal cursor past lines no reader needs any
    more, so the journal can be reaped: the tool stream, subagent lines,
    unstamped lines and every session's conversation already reflected. It
    stops at the first line of a session not reflected yet."""
    try:
        state.prune({str(e.get("session")) for e in store.journal_entries() if e.get("session")})
    except (OSError, ValueError):
        pass  # not pruned: the next reflection does it
    try:
        through = state.all_through()
        lease, cursor, indexed, reached = store.begin_synth_read(None)
    except (OSError, ValueError):
        return
    try:
        done = reached
        for n, entry in indexed:
            if unreflected(entry, through):
                done = n - 1
                break
        if done > cursor:
            store.commit_synth_cursor(lease, done)
    finally:
        store.end_synth_read(lease)
    try:
        store.reap_journal()
    except Exception:  # noqa: BLE001 — a failed reap never costs a reflection
        pass


#: One reflection at a time per chat (store and session) on this worker, per
#: event loop: a second close of the same chat waits for the first and then
#: re-reads its watermark; another chat never waits. An asyncio lock: waiting
#: for it never blocks the loop, and it is never a file lock held across the
#: model call.
_TURNS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


_USERS: "weakref.WeakKeyDictionary[asyncio.Lock, int]" = weakref.WeakKeyDictionary()


class _TurnBusy(Exception):
    """Another close of the same chat held its reflection past the wait."""


@asynccontextmanager
async def _chat_turn(root: Path, session: str, timeout: float) -> AsyncIterator[None]:
    """Hold this chat's reflection lock; :class:`_TurnBusy` when another
    close of the same chat kept it past ``timeout``. A chat's entry is dropped once no
    close holds or waits for it, so the table stays as small as the closes
    in flight."""
    locks = _TURNS.setdefault(asyncio.get_running_loop(), {})
    key = f"{Path(root)}\0{session}"
    lock = locks.get(key)
    if lock is None:
        lock = locks[key] = asyncio.Lock()
    _USERS[lock] = _USERS.get(lock, 0) + 1
    try:
        try:
            await asyncio.wait_for(lock.acquire(), timeout=timeout)
        except TimeoutError:
            raise _TurnBusy from None
        try:
            yield
        finally:
            lock.release()
    finally:
        _USERS[lock] -= 1
        if not _USERS[lock] and locks.get(key) is lock:
            del locks[key]


def _reflected_through(store: Any, session: str, entries: list[dict]) -> float:
    """The watermark after reflecting ``entries``: the newest ``ts`` read, but
    below any line the chat added after them. The watermark compares
    timestamps, so a line stamped no later than ``newest`` (a clock set back,
    a coarse clock) would otherwise count as reflected and never be read;
    this way the next close reads it, with some of these lines again."""
    newest = max(_float(e.get("ts")) for e in entries)
    journal = session_entries(store, session, 0.0)
    last = next((i for i in range(len(journal) - 1, -1, -1) if journal[i] == entries[-1]), None)
    if last is None:
        return newest
    early = [ts for ts in (_float(e.get("ts")) for e in journal[last + 1:]) if ts <= newest]
    return math.nextafter(min(early), -math.inf) if early else newest


async def _mark(synth: Any, state: ReflectionState, session: str, entries: list[dict]) -> None:
    through = _reflected_through(synth._store, session, entries)
    try:
        await asyncio.to_thread(state.mark, session, through)
    except OSError as exc:
        # Not marked: the chat's next close reads these turns again.
        synth.last_error = f"reflection state not saved: {exc}"
        return
    try:
        await asyncio.to_thread(echoes.note, synth._store, session, entries)
    except OSError:
        pass  # a repeat of these lines goes unnoticed, nothing more


async def reflect(synth: Any) -> list[str]:
    """One reflection of this chat's new turns. Returns the change names.

    Runs on the chat's own route (provider row, model, effort), under the
    learner's daily budget and per-billing caps; a model the chat backs off
    is skipped. A session that failed the gate is marked reflected; one that
    could not be reflected (budget, backoff, provider error, busy) is not, so
    the next settle retries it, and so is one whose facts the store could
    not save. Chats reflect concurrently; a second close of the same chat
    waits cooperatively for the first, then reads the session's watermark
    again before any call is paid for. What it reflects is fixed before that
    wait: the chat may be open again by then, on another provider, and its
    new turns belong to its next close."""
    synth.last_pass_failed = False
    synth.last_pass_skipped = False
    store = synth._store
    session = getattr(synth, "_own_session", None) or getattr(synth, "_session_id", None)
    if not synth.enabled(refresh=True) or not session:
        synth.last_pass_skipped = True
        return []
    written = session_entries(store, str(session), 0.0)
    try:
        async with _chat_turn(store.root, str(session), REFLECTION_WAIT_SECONDS):
            return await _reflect_turn(synth, store, str(session), written)
    except _TurnBusy:
        synth.last_pass_skipped = True
        synth._log_pass("reflection", [], ran=False, counts_toward_yield=False,
                        extra={"session": str(session), "outcome": "skipped", "reason": "busy"})
        return []


async def _reflect_turn(synth: Any, store: Any, session: str, written: list[dict]) -> list[str]:
    """Reflect the lines of ``written`` (the chat's journal when it closed)
    that no earlier reflection read and no Forget purged."""
    from fluid.codemode.continual import (
        InferenceBudgetExhausted,
        SynthesisIncomplete,
        SynthesisProviderError,
    )
    from fluid.codemode.facts import MemoryStorageError

    state = ReflectionState(store.root)
    forgotten_before = store._facts.snapshot().get("forgotten_before", 0)
    try:  # a Forget whose cleanup was cut short is finished before anything is read
        await asyncio.to_thread(store.purge_forgotten_evidence)
    except OSError as exc:
        synth.last_error, synth.last_pass_failed = f"cleanup after a Forget: {exc}", True
        return []
    through = state.through(session)
    floor = max(through, _float(forgotten_before))
    # A Forget keeps of these what only the permissions reader may see; the
    # journal has it since, not ``written``.
    left = [e for e in session_entries(store, session, through) if e.get("kind") == OWNER_KIND]
    entries = [e for e in written if _float(e.get("ts")) > floor and e.get("kind") != OWNER_KIND]
    read = left + entries
    words = standing.to_read(read)
    # Words a model must not be shown are no lesson either.
    entries = [e for e in entries if e.get("kind") != "user" or not standing.flagged(e)]
    if not read:
        advance_cursor(store, state)
        return []
    turns = sum(1 for e in entries if e.get("kind") == "user")
    base = {"session": session, "turns": turns}
    projects = Counter(e.get("project") for e in entries if e.get("project"))
    project = projects.most_common(1)[0][0] if projects else synth._project
    signals = gate(entries, continued=through > 0)
    said_before = await asyncio.to_thread(echoes.find, store, session, entries)
    if echoes.worth_a_call(said_before):
        signals.append("said before")
    if not signals and not words:
        await _mark(synth, state, session, read)
        synth.last_pass_skipped = True
        synth._log_pass("reflection", [], ran=False, counts_toward_yield=False,
                        extra={**base, "outcome": "skipped", "reason": "no_signal"})
        advance_cursor(store, state)
        return []
    synth._budget(refresh=True)
    synth._apply_target()
    synth._size_request()
    if synth._backing_off(synth.backoff_key()):
        synth.last_pass_skipped = True
        synth._log_pass("reflection", [], ran=False, counts_toward_yield=False,
                        extra={**base, "outcome": "skipped", "reason": "backoff", "signals": signals})
        return []
    original_project = synth._project
    synth._project = project
    try:
        async def ask(prompt: str, system: str) -> str:
            answer, _ = await synth._complete(prompt, system, reserve=0)
            if store._facts.snapshot().get("forgotten_before", 0) > forgotten_before:
                raise standing.Forgotten  # its text must not come back
            return answer

        try:
            # What he allows or wants to be asked about, in any words: every
            # chat he wrote in is read for it, whatever else it is worth.
            if words:
                words = words + standing.unread(store, session, {e.get("place") for e in words}, state.all_through())
            granted = await standing.read(
                store._facts, words, None, ask, hear=state.hear,
                heard=[x for ids in state.all_heard().values() for x in ids]) if words else []
            if not signals:
                await _mark(synth, state, session, read)
                synth.last_error = None
                with suppress(Exception):
                    store.clear_learner_backoff(synth.backoff_key())
                synth._log_pass("reflection", granted, consumed=len(entries), counts_toward_yield=False,
                                extra={**base, "outcome": "ran", "signals": ["permission"],
                                       "permissions": len(granted)})
                advance_cursor(store, state)
                return granted
            prompt = build_input(synth, entries, signals, synth._prompt_limit, said_before)
            text, usage = await synth._complete(prompt, REFLECT_SYSTEM, reserve=0)
        except standing.Forgotten:
            return []
        except (OSError, MemoryStorageError) as exc:  # the store, not the words: read again next close
            synth.last_error, synth.last_pass_failed = f"permission: not saved ({exc})", True
            synth._log_pass("reflection", [], error=synth.last_error, counts_toward_yield=False,
                            extra={**base, "outcome": "error", "signals": signals})
            return []
        except InferenceBudgetExhausted:
            synth._latch_spent_day()
            synth._log_budget_spent("reflection")
            return []
        except (SynthesisIncomplete, SynthesisProviderError) as exc:
            synth.last_error = str(exc)
            retry = synth._note_failure(synth.last_error)
            synth._log_pass("reflection", [], error=synth.last_error, usage=exc.usage,
                            retry_after_s=retry, counts_toward_yield=False,
                            extra={**base, "outcome": "error", "signals": signals})
            return []
        if store._facts.snapshot().get("forgotten_before", 0) > forgotten_before:
            return []  # a Forget landed during the call: its text must not come back
        errors: list[str] = []
        inbox = ProposalInbox(store.root)
        changed, counts = await apply_output(synth, text, entries, session, inbox, errors)
        changed += granted
        counts.update({"permissions": len(granted)} if granted else {})
    finally:
        synth._project = original_project
    synth.last_error = None
    if counts.get("unsaved"):
        # A fact the store could not save would be lost for good if the
        # watermark moved: leave it, so the next close reflects these turns
        # again (rules and facts already saved repeat without a copy).
        synth.last_pass_failed = True
    else:
        await _mark(synth, state, session, read)
    try:
        store.clear_learner_backoff(synth.backoff_key())
    except Exception:  # noqa: BLE001
        pass
    if errors:
        synth.last_error = "; ".join(filter(None, [*errors, synth.last_error]))
    if changed:
        # The health check reads this as "the learner is saving facts".
        with suppress(Exception):  # a missed note never costs a reflection
            store.note_learner_pass(True, now=time.time())
    synth._log_pass("reflection", changed, error=synth.last_error, consumed=len(entries),
                    output_preview=text, usage=usage, stop_reason=synth.last_stop_reason,
                    counts_toward_yield=False,
                    extra={**base, "outcome": "ran", "signals": signals, **counts})
    advance_cursor(store, state)
    return changed

"""A model the user asked for, on one StartSession or Task start (#1830).

An agent may pass ``model`` to run one new chat or subagent on a model other
than the one it would get anyway (the agent's pin, else the owner's subagent
default; for a new chat, the caller's own model). Any model this install can
run is eligible: a Claude registry alias or a model on an enabled provider's
curated list. Native Claude overrides accept family names only, never version
pins or legacy ids. Provider ids and display names match with case and separators
ignored, without fuzzy or distinctive-word guesses.
Exact app ids (``sonnet``, ``prov:<providerId>:<modelId>``) still work;
ambiguous names require an exact id and never choose catalog order.

The model the agent "feels like" is never used on its word. A different model
runs only when the user asked for it, checked here by the host:

1. **Named by the user.** :func:`user_texts` collects every message the user
   typed in the calling chat (:data:`USER_SOURCES`: ``user``, ``queue``, the
   first message of a chat started on a new branch, ``worktree``, and an HTTP
   API message, ``api``), so a standing instruction such as "spin up Opus
   sub-agents" keeps counting after later messages. A Task worker is followed
   up to its top-level chat, and a chat another chat started with
   StartSession to every owner-typed message in its originating chats on this
   worker (up to 16 real launch links, stopping at a loop, a missing origin
   or a different principal). Ordinary MessageSession context is not ancestry.
   The sending principal must own the chat, using api_user_scope's legacy
   worker inheritance. The fast history window is newest-first, at most 512
   rows and 262144 history characters across the chain. On a miss, a five-second
   paged search checks older messages and saved naming in launch ancestors;
   oversized fallback messages are skipped. Successful naming
   is saved as an exact chat/model/principal receipt with its own-message
   provenance, so later starts need no rescan. Naming another model keeps both
   acceptable; revocation is not parsed. Peer messages
   (``agent_message`` turns), connector channels, tool output, notices and
   model text are never turns of those sources, so they never count. Two
   turns of those sources hold text the user did not write and are read
   narrower: an answer to the agent's question counts its answer, not the
   question, and a voice call's hand-off (written by the voice model) does
   not count.
   :func:`named_by_user` then looks for the model's id, alias or display
   name, case-insensitively with separators ignored ("GPT-6 Astra",
   "gpt 6 astra", "gpt6astra"), or for one distinctive word of its name
   ("astra") when no other eligible model shares that word.
2. **Remembered by the owner.** Otherwise (after the recent-message window,
   before the slower older-history search) :func:`remembered_by_owner`
   reads the calling chat's principal's saved memories, one snapshot per
   start. A model counts when a live memory names it positively: saved at
   the user's request (``protected``; an agent's own durable save and
   learned or inferred facts are the agent's word, not the owner's), not
   harvested from tool output, not archived, superseded or conflicted,
   visible on this worker, scoped ``global`` or to the calling chat's
   project, and clean under the injection screen. Names match exactly as
   in 1. A name only in a negated clause ("NEVER use any Fable model",
   "..., not GPT 6.1 Sol", "Sol is poor at frontend") does not count
   (:func:`affirmed_clauses`); a negation also covers the rest of its list
   ("NEVER use Fable, Mythos or Grok") until a part starts with "use ...".
   Nothing is saved for this path: a corrected, superseded or forgotten memory stops authorizing at the next start. The
   start's receipt and log name the memory ("model gpt-6.1-sol accepted:
   owner memory m260"). The Task roster lists these memories under the
   subagent default (:func:`routing_block`) so the agent can pick per job.
   The owner's own standing messages (``fluid.codemode.standing``) count too,
   by the sentence that gives lasting leave (:func:`routing_text`).
3. **Approved by the owner.** Otherwise :func:`confirm` raises the ordinary
   permission prompt ("Start ... on GPT-6 Astra instead of Opus?"), in every
   permission mode, Bypass included, and never from a saved rule. Away mode,
   a denial or no answer refuses the start; nothing falls back to the
   requested model or to the session's model. A yes covers that model for
   the rest of the chat (its top-level chat, for a Task worker), and starts
   that need the same answer while the prompt is open wait for it instead
   of each raising a prompt of their own. An answered approval receipt in the
   existing ``pending_interactions`` table persists that exact chat/model
   pair across restarts; it is not a saved tool rule or a grant to other chats.
   Deleting the chat deletes its receipts. No schema migration is needed.

The choice applies to that one start. It never changes an agent's pin or the
subagent default.
"""
from __future__ import annotations

import logging
import os
import re
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from fluid.codemode.routing import affirmed_clauses, is_instruction

logger = logging.getLogger(__name__)

# How the prompt and the receipts name the ways a model is accepted.
NAMED = "named_by_user"
REMEMBERED = "remembered_by_owner"
APPROVED = "approved_by_owner"
SOURCES = (NAMED, REMEMBERED, APPROVED)

# The pseudo-tool the owner's prompt is raised under. Its own name keeps a
# remembered "always" answer on this prompt from ever approving the
# StartSession or Task tool itself; the prompt skips saved rules anyway.
PROMPT_TOOL = "ModelSwitch"

# Words too generic to stand for one model on their own, even when only one
# eligible model happens to contain them.
_GENERIC_WORDS = frozenset({
    "claude", "gpt", "grok", "gemini", "llama", "model", "models", "chat", "mini",
    "nano", "pro", "max", "preview", "latest", "turbo", "flash", "lite", "fast",
    "instruct", "large", "small", "medium", "high", "low", "thinking", "reasoning",
    "beta", "free", "plus", "ultra", "code", "coder", "vision", "online", "exp",
    "experimental", "new", "the", "base", "open", "auto", "default", "standard",
    "anthropic", "openai", "google", "meta", "xai", "mistral", "deepseek", "qwen",
})
_CHAIN_LIMIT = 16

# (top-level chat id, model) pairs the owner approved at a prompt, and the
# prompts open right now, by the same key (see :func:`confirm`).
_APPROVED: set = set()
_ASKING: Dict[Tuple[str, str, Optional[str]], Any] = {}


@dataclass(frozen=True)
class Choice:
    """An eligible model: its app id, provider (None = Claude) and bare id."""
    model: str
    provider_id: Optional[str]
    model_id: str


@dataclass(frozen=True)
class Acceptance:
    """How a start's model was accepted: one of :data:`SOURCES`, and for
    :data:`REMEMBERED` the memory id and the line the receipt shows."""
    source: str
    memory_id: Optional[str] = None
    note: Optional[str] = None

    def record(self) -> Dict[str, Any]:
        """The receipt fields beyond ``source``/``instead_of``."""
        return {key: value for key, value in (("memory_id", self.memory_id),
                                               ("accepted", self.note)) if value}


# ---------------------------------------------------------------------------
# Eligibility
# ---------------------------------------------------------------------------

def app_id(provider_id: Optional[str], model_id: Optional[str]) -> Optional[str]:
    """The app-format id for a model on a leg (None = Claude), or None."""
    text = (model_id or "").strip()
    if not text:
        return None
    from app.core.query_options import decode_provider_model, is_native_claude_model

    decoded = decode_provider_model(text)
    if decoded is not None:
        return f"prov:{decoded[0]}:{decoded[1]}"
    if provider_id:
        return f"prov:{provider_id}:{text}"
    if is_native_claude_model(text):
        from app.core.model_registry import normalize_picked

        # On a subscription a full id is inherited and sent on as itself.
        return normalize_picked(text)
    return text


def active_account_model(model: str) -> str:
    """Follow only the account of a composite, never change its model id."""
    from app.core.query_options import decode_provider_model
    from app.db.model_providers import resolve_model_provider

    decoded = decode_provider_model(model)
    if decoded:
        row = resolve_model_provider(decoded[0])
        if row:
            return f"prov:{row['id']}:{decoded[1]}"
    return model


def canonical(value: str, leg: Optional[str] = None) -> str:
    """``value`` in app-format, without asking whether it runs here.

    A ``prov:`` composite and a Claude name stand for themselves; any other
    bare id is read as a model of ``leg`` (the caller's or target's provider),
    the way Task has always read a bare id.
    """
    from app.core.query_options import is_native_claude_model

    text = value.strip()
    if text.startswith("prov:") or is_native_claude_model(text) or not leg:
        return app_id(None, text) or text
    return f"prov:{leg}:{text}"


def resolve(value: Any, leg: Optional[str] = None, *, runs_here: bool = True) -> Choice:
    """The eligible model ``value`` names, or ``ValueError`` saying why not.

    ``runs_here``: the model must run on this worker (enabled provider whose
    list holds it, with credentials). A start on another worker is checked
    by that worker instead.
    """
    if not isinstance(value, str) or not value.strip() or len(value) > 300:
        raise ValueError("model must be a non-empty model id of at most 300 characters.")
    from app.core.query_options import decode_provider_model
    from app.core import subagent_default
    from app.core.claude_api_provider import is_claude_api_id
    from app.core.task_dispatch import _credential_gap

    text = value.strip()
    explicit = decode_provider_model(text)
    catalog = _catalog()
    gaps: Dict[str, Optional[str]] = {}

    def checked(model: str) -> Tuple[Optional[str], Optional[str]]:
        if not runs_here and decode_provider_model(model):
            return model, None  # The receiver MUST check its own eligibility.
        normalized, error = subagent_default.normalize_model(model)
        decoded = decode_provider_model(model)
        if not error and decoded:
            pid = decoded[0]
            if pid not in gaps:
                gaps[pid] = _credential_gap(pid)
            error = gaps[pid]
        return (None, error) if error else (normalized, None)

    # Preserve exact composites and family aliases. A provider id is opaque:
    # never normalize it or escape its scope to find another match.
    wanted = canonical(text, leg)
    # Legacy normalization may intentionally migrate old stored versions onto
    # today's alias. An explicit override must instead match the actual route.
    from app.core.model_registry import model_values

    exact = explicit is not None or text in model_values()
    normalized, reason = checked(wanted) if exact else (None, None)
    if not runs_here and explicit and wanted not in catalog:
        # Known spoken composites can be normalized locally, but a canonical
        # id configured only on the destination still goes there for validation.
        normalized = None
    if not normalized:
        fingerprint = "".join(_tokens(explicit[1] if explicit else text))
        matches = []
        for model, names in catalog.items():
            decoded = decode_provider_model(model)
            if explicit and (not decoded or decoded[0] != explicit[0]):
                continue
            if not explicit and decoded and is_claude_api_id(decoded[0]):
                # Its names are also the Claude subscription's: a bare name is
                # the subscription; only prov:claude-api:<model> names the key.
                continue
            if fingerprint and any(fingerprint == "".join(_tokens(name)) for name in names):
                candidate, error = checked(model)
                if candidate:
                    matches.append(candidate)
                elif reason is None:
                    reason = error
        matches = sorted(set(matches))
        if len(matches) == 1:
            normalized = matches[0]
        elif not matches and not runs_here and explicit:
            normalized = wanted
        elif len(matches) > 1:
            choices = ", ".join([model for model in matches if len(model) <= 300][:20])
            suffix = " (additional matches omitted)" if len(matches) > 20 else ""
            raise ValueError(f"Model '{text}' is ambiguous. Specify an exact model id: {choices}{suffix}.")
    if not normalized:
        available = []
        for model in sorted(catalog):
            decoded = decode_provider_model(model)
            if explicit and (not decoded or decoded[0] != explicit[0]):
                continue
            candidate, _ = checked(model)
            if candidate and len(candidate) <= 300:
                available.append(candidate)
            if len(available) == 20:
                break
        hint = ("Choose one of: " + ", ".join(available) + " (at most 20 shown)."
                if available else "No eligible models are configured in this scope.")
        location = "on this worker" if runs_here else "from this worker's enabled registry"
        words = _tokens(text)
        if reason is None and not explicit and words and words[0] in {"claude", *model_values()}:
            reason = ("For native Claude, use a family name (haiku, sonnet or opus); it runs "
                      "that family's current version. Explicit version pins, legacy ids and [1m] "
                      "forms are not supported. If the owner asked for a specific version, get "
                      "their agreement before using a family name; never substitute after refusal.")
        raise ValueError(f"Model '{text}' cannot run {location}: "
                         f"{(reason or 'No matching model id or display name.')[:500]} {hint}")
    decoded = decode_provider_model(normalized)
    provider_id, model_id = (decoded[0], decoded[1]) if decoded else (None, normalized)
    return Choice(model=normalized, provider_id=provider_id, model_id=model_id)


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------

def _tokens(text: Any) -> List[str]:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).split()


def _provider_rows() -> List[Dict[str, Any]]:
    try:
        from app.db.model_providers import get_enabled_model_providers

        return list(get_enabled_model_providers() or [])
    except Exception:  # noqa: BLE001 — names fall back to the id alone
        logger.debug("Could not list providers for model names", exc_info=True)
        return []


def _entries(row: Dict[str, Any]) -> List[Dict[str, Any]]:
    import json

    models = row.get("models_json")
    if isinstance(models, str):
        try:
            models = json.loads(models)
        except ValueError:
            models = None
    return [entry for entry in models or [] if isinstance(entry, dict) and entry.get("id")]


def _catalog() -> Dict[str, Tuple[str, ...]]:
    """Every eligible model's app id and the names it goes by."""
    from app.core.model_registry import MODELS

    # CLI aliases are owned by the CLI and can differ from the native API ids.
    # Do not infer a native version pin from either table. Stored configuration
    # migrations use normalize_model separately, not this explicit-request list.
    names = {option.value: (option.value, option.label) for option in MODELS}
    for row in _provider_rows():
        for entry in _entries(row):
            model_id = str(entry["id"])
            spelled = [model_id, model_id.rsplit("/", 1)[-1]]
            for key in ("label", "name", "display_name"):
                if isinstance(entry.get(key), str) and entry[key].strip():
                    spelled.append(entry[key])
            names[f"prov:{row.get('id')}:{model_id}"] = tuple(dict.fromkeys(spelled))
    return names


def names_for(model: str, catalog: Optional[Dict[str, Tuple[str, ...]]] = None) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """``(full names, distinctive words)`` the user may call ``model`` by."""
    catalog = _catalog() if catalog is None else catalog
    from app.core.query_options import decode_provider_model

    decoded = decode_provider_model(model)
    full = catalog.get(model) or ((decoded[1], decoded[1].rsplit("/", 1)[-1]) if decoded else (model,))
    others = set()
    for other, spelled in catalog.items():
        if other != model:
            for name in spelled:
                others.update(_tokens(name))
    words = []
    for name in full:
        for token in _tokens(name):
            if (token.isalpha() and len(token) >= 3 and token not in _GENERIC_WORDS
                    and token not in others and token not in words):
                words.append(token)
    return tuple(full), tuple(words)


def _mentions(text_tokens: Sequence[str], name: str) -> bool:
    """Whether ``name`` spans whole words, with separators ignored."""
    from itertools import accumulate

    target = "".join(_tokens(name))
    boundaries = set(accumulate(map(len, text_tokens), initial=0))
    joined = "".join(text_tokens)
    return bool(target) and any(joined.startswith(target, start) and start + len(target) in boundaries
                                for start in boundaries)


def _directed(text: str, model: str) -> bool:
    name = re.escape(model)
    for part in re.split(r"[,:;\n]|(?<=[.!?])\s+", text):
        if re.search(rf"(?<![\w-]){name}(?![\w-])", part, re.I) and (
                is_instruction(part) or re.fullmatch(
                    rf"\s*(?:just\s+)?{name}(?:\s+please)?[.!]?\s*", part, re.I)):
            return True
    return False


def _family_consent(model: str, text: str) -> Optional[bool]:
    """Plain consent, qualification, or no request, within the model's clause."""
    name = re.escape(model)
    gap = r"(?:[\W_]|\b(?:model|version|build|release|at|with)\b)*"
    number = r"(?:v?\d+(?:\.\d+)?|zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand)\b"
    qualified = (rf"\b(?:old|older|previous|prior|legacy|last|earlier|original|\d+\.\d+|\d{{4}})\s+{name}\b|"
                 rf"\b(?:claude\s+\d+(?:\.\d+)?|\d+(?:\.\d+)?\s+version\s+of)\s+{name}\b|"
                 rf"(?<=[\w-])-{name}\b|\b{name}(?:-[\w-]+|{number}|"
                 rf"\s+(?:(?:(?:at|with)\s+)?(?:model|version|build|release)[\W_]+)?{number}|"
                 rf"{gap}(?:v?\d+\.\d+|1m)\b|[\s,:/()\[\]{{}}—–-]+{number}(?=[\s)\]}}]*(?:$|[.,;:!?])))")
    mentioned = False
    for sentence in re.split(r"(?<=[.!?])\s+|\n", str(text or "")):
        plain, pins = re.subn(qualified, "", sentence, flags=re.I)
        mentioned |= bool(pins)
        if sentence.rstrip().endswith("?") and (pins or not _directed(sentence, model)):
            continue
        mentioned |= bool(re.search(rf"\b{name}\b", sentence, re.I))
        if any(re.search(rf"(?<![\w-]){name}(?![\w-])", part, re.I) for part in affirmed_clauses(plain)):
            return True
    return False if mentioned else None


def is_claude_api_model(model: Any) -> bool:
    """Whether ``model`` is bound to the saved Anthropic key (Claude API)."""
    from app.core.claude_api_provider import is_claude_api_id
    from app.core.query_options import decode_provider_model

    decoded = decode_provider_model(model) if isinstance(model, str) else None
    return bool(decoded and is_claude_api_id(decoded[0]))


def named_by_user(model: str, texts: Iterable[str],
                  catalog: Optional[Dict[str, Tuple[str, ...]]] = None) -> bool:
    """Whether any of ``texts`` names ``model``. Never for a Claude API model."""
    from app.core.model_registry import model_values

    if is_claude_api_model(model):
        # Its model names are also the Claude subscription's, and no phrasing
        # test separates "use the Claude API" from "don't use the Claude API"
        # reliably enough to bill a key on it: the owner approves in a prompt.
        return False
    if model in model_values():
        return any(_family_consent(model, text) is True for text in texts)
    full, words = names_for(model, catalog)
    return any(any(_mentions(_tokens(text), name) for name in full)
               or any(word in _tokens(text) for word in words) for text in texts)


def label(model: Optional[str]) -> str:
    """A short human name: "GPT-6 Astra (Lane)" or "Opus"."""
    if not model:
        return "no model"
    from app.core.query_options import decode_provider_model

    decoded = decode_provider_model(model)
    if decoded is None:
        from app.core.model_registry import get_model

        option = get_model(model)
        return option.label if option is not None else model
    for row in _provider_rows():
        if row.get("id") == decoded[0]:
            entry = next((e for e in _entries(row) if e.get("id") == decoded[1]), {})
            name = entry.get("label") if isinstance(entry.get("label"), str) else decoded[1]
            return f"{name} ({row.get('name') or decoded[0]})"
    return f"{decoded[1]} ({decoded[0]})"


def provider_label(provider_id: Optional[str]) -> str:
    from app.core.agent_provider_models import task_model_choices

    return task_model_choices(provider_id or None)[0]


# ---------------------------------------------------------------------------
# What the user typed
# ---------------------------------------------------------------------------

# Turn sources whose prompt is what the user typed into the chat: a message
# (``user``), one sent while a turn ran (``queue``), the first message of a
# chat started on a new branch (``worktree``) and a message sent through the
# HTTP API (``api``). Connector channels (other people can post there), peer
# messages, wakes, resumes and automations are not.
USER_SOURCES = ("user", "queue", "worktree", "api")
_SOURCES_SQL = ", ".join(f"'{source}'" for source in USER_SOURCES)


def _answer_text(cursor, session_id: str, request_id: Any, budget: List[int]) -> Optional[str]:
    """The user's answers to the agent's question ``request_id``, without the
    question itself (the agent wrote that), or None."""
    from app.core.user_question_handler import QUESTION_KIND, resolve_answer_envelope
    from app.db.base import parse_jsonb

    if not request_id:
        return None
    cursor.execute("SELECT payload, answer, length(CAST(payload AS TEXT)) + "
                   "length(CAST(answer AS TEXT)) AS scan_chars FROM pending_interactions "
                   "WHERE session_id=%s AND kind=%s AND payload ->> 'request_id'=%s "
                   "AND length(CAST(payload AS TEXT)) + length(CAST(answer AS TEXT)) <= %s LIMIT 1",
                   (session_id, QUESTION_KIND, request_id, budget[0]))
    for row in cursor.fetchall():
        budget[0] -= row["scan_chars"]
        payload = parse_jsonb(row.get("payload")) or {}
        if not isinstance(payload, dict) or payload.get("request_id") != request_id:
            continue
        answers = resolve_answer_envelope(parse_jsonb(row.get("answer")))
        keys = [str(q.get("question") or "") for q in payload.get("questions") or [] if isinstance(q, dict)]
        return "\n".join(
            ", ".join(map(str, answers[key])) if isinstance(answers[key], list) else str(answers[key])
            for key in keys if key in answers)
    return None


def _typed(cursor, session_id: str, rows: Iterable[Dict[str, Any]], *,
           session: Optional[Dict[str, Any]] = None,
           answer_budget: Optional[List[int]] = None) -> List[str]:
    """The text the user typed in each turn row: a voice call's hand-off
    (written by the voice model) is left out, and an answer to the agent's
    question keeps only the answer."""
    from app.core.turn_manager import VOICE_DELEGATION
    from app.core.api_user_scope import session_api_user_id, turn_api_user_id
    from app.db import database
    from app.db.base import parse_jsonb

    session = session if session is not None else database.get_session(session_id)
    principal = session_api_user_id(session)
    texts = []
    for row in rows:
        prompt = row.get("prompt")
        payload = parse_jsonb(row.get("payload")) or {}
        payload = payload if isinstance(payload, dict) else {}
        if turn_api_user_id(payload, row.get("source"), session) != principal:
            continue
        if not isinstance(prompt, str) or payload.get(VOICE_DELEGATION):
            continue
        if "question_request_id" in payload:
            prompt = _answer_text(cursor, session_id, payload["question_request_id"],
                                  answer_budget if answer_budget is not None else [262144])
            if prompt is None:
                continue
        texts.append(prompt)
    return texts


def _user_rows(cursor, session_id: str, rows_left: int, chars_left: int) -> List[Dict[str, Any]]:
    """Newest delivered messages, bounded before their text leaves the database.

    The shared budget is 512 rows / 262144 characters (at most 1 MiB UTF-8),
    including payloads and question-answer envelopes, across the entire launch
    chain. Oversized history stops
    the window; a successful naming is saved separately and needs no rescan.
    """
    cursor.execute(
        "SELECT * FROM (SELECT recent.*, SUM(length(prompt) + "
        "length(COALESCE(CAST(payload AS TEXT), ''))) OVER (ORDER BY position DESC) AS scan_chars "
        "FROM (SELECT id, prompt, payload, source, position FROM turns WHERE session_id=%s "
        f"AND source IN ({_SOURCES_SQL}) AND state <> 'queued' "
        "ORDER BY position DESC LIMIT %s) recent) bounded "
        "WHERE scan_chars <= %s ORDER BY position", (session_id, rows_left, chars_left))
    return [dict(row) for row in cursor.fetchall()]


def chat_of(session_id: str) -> str:
    """Top-level Task chat, stopping at a missing or different-principal parent."""
    from app.core.api_user_scope import session_api_user_id
    from app.db import database
    from app.core.remote_task import report_owed

    current = session_id
    seen = {current}
    row = database.get_session(current)
    principal = session_api_user_id(row)
    for _ in range(_CHAIN_LIMIT):
        if not row or not row.get("is_worker") or report_owed(current):
            break
        parent = row.get("parent_session_id")
        parent_row = database.get_session(parent) if parent else None
        if not parent_row or parent in seen or session_api_user_id(parent_row) != principal:
            break
        current, row = parent, parent_row
        seen.add(current)
    return current


def _user_evidence(session_id: str) -> List[Dict[str, Any]]:
    """Same-principal user messages through real launch ancestry only."""
    try:
        from app.core.api_user_scope import session_api_user_id
        from app.core.session_orchestration import _start_turn
        from app.db import database
        from app.db.base import get_db

        current = chat_of(session_id)
        principal = session_api_user_id(database.get_session(session_id))
        seen = set()
        evidence = []
        rows_left, chars_left = 512, 262144
        with get_db() as conn:
            cursor = conn.cursor()
            for _ in range(_CHAIN_LIMIT + 1):
                row = database.get_session(current)
                if not row or current in seen or session_api_user_id(row) != principal:
                    break
                seen.add(current)
                rows = _user_rows(cursor, current, rows_left, chars_left)
                rows_left -= len(rows)
                chars_left -= max((r["scan_chars"] for r in rows), default=0)
                answer_budget = [chars_left]
                for turn in rows:
                    texts = _typed(cursor, current, [turn], session=row, answer_budget=answer_budget)
                    if texts:
                        evidence.append({"text": texts[0], "turn_id": turn["id"],
                                         "session_id": current, "api_user_id": principal})
                chars_left = answer_budget[0]
                if rows_left <= 0 or chars_left <= 0:
                    break
                # The sender on the durable StartSession launch is the immediate
                # parent. orchestration_root is a shared PEER budget, not consent.
                start = _start_turn(current) or {}
                payload = start.get("payload") or {}
                if payload.get("orchestration_remote_origin"):
                    break
                sender = payload.get("orchestration_sender")
                if not sender:
                    break
                current = chat_of(sender)
        return evidence
    except Exception:  # noqa: BLE001 — no evidence means the owner is asked
        logger.warning("Could not read the user's messages for %s", session_id, exc_info=True)
        return []


class _NativeSearchIncomplete(RuntimeError):
    """Unknown newest native request: saved routing cannot grant consent."""


def _find_named(session_id: str, model: str, *, recent: bool = True,
                older: bool = True) -> Optional[Dict[str, Any]]:
    """The user's message naming ``model``: ``recent`` searches the bounded
    newest-first window, ``older`` the paged five-second fallback."""
    from app.core.model_registry import model_values

    catalog = _catalog()
    native = model in model_values()

    def mentions(texts):
        return (any(_family_consent(model, text) is not None for text in texts) if native
                else named_by_user(model, texts, catalog))

    if recent and not native:
        evidence = _user_evidence(session_id)
        match = next((row for row in evidence if mentions([row["text"]])), None)
        if match or not older:
            return match
    # First use after upgrade must not discard an old standing instruction.
    # Page by the indexed turn position rather than loading all history. A
    # five-second budget bounds the fallback, not the age of the instruction.
    # Saved ancestor naming also survives transcript retention and handoff.
    import time
    from app.core.api_user_scope import session_api_user_id
    from app.core.session_orchestration import _start_turn
    from app.db import database, interactions
    from app.db.base import get_db

    deadline = time.monotonic() + 5
    current = chat_of(session_id)
    principal = session_api_user_id(database.get_session(session_id))
    seen = set()
    plain_evidence = None
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            for _ in range(_CHAIN_LIMIT + 1):
                session = database.get_session(current)
                if (not session or current in seen
                        or session_api_user_id(session) != principal):
                    break
                seen.add(current)
                before = float("inf")
                while time.monotonic() < deadline:
                    cursor.execute(
                        "SELECT id, source, position, "
                        "length(prompt) + length(CAST(payload AS TEXT)) AS scan_chars, "
                        "CASE WHEN length(prompt) + length(CAST(payload AS TEXT)) <= 65536 "
                        "THEN prompt END AS prompt, "
                        "CASE WHEN length(prompt) + length(CAST(payload AS TEXT)) <= 65536 "
                        "THEN payload END AS payload FROM turns WHERE session_id=%s "
                        f"AND source IN ({_SOURCES_SQL}) AND state <> 'queued' "
                        "AND position < %s ORDER BY position DESC LIMIT 4",
                        (current, before))
                    rows = [dict(row) for row in cursor.fetchall()]
                    if not rows:
                        break
                    for turn in rows:
                        if time.monotonic() >= deadline:
                            if native:
                                raise _NativeSearchIncomplete
                            return None
                        # Omitted text may contain a newer pin. Neither saved
                        # routing nor an older naming receipt can authorize it.
                        if native and (turn.get("scan_chars") or 0) > 65536:
                            raise _NativeSearchIncomplete
                        texts = _typed(cursor, current, [turn], session=session)
                        if time.monotonic() >= deadline and native:
                            raise _NativeSearchIncomplete
                        if mentions(texts):
                            evidence = {"turn_id": turn["id"], "session_id": current,
                                        "api_user_id": principal, "text": texts[0]}
                            if native and _family_consent(model, texts[0]) is True and not _directed(texts[0], model):
                                # Narrative naming cannot supersede an older qualified request.
                                plain_evidence = plain_evidence or evidence
                                continue
                            return evidence
                    before = rows[-1]["position"]
                if time.monotonic() >= deadline:
                    break
                if _has_named(current, model):
                    return interactions.get_interaction(_named_id(current, model))["payload"]
                payload = (_start_turn(current) or {}).get("payload") or {}
                if payload.get("orchestration_remote_origin") or not payload.get("orchestration_sender"):
                    break
                current = chat_of(payload["orchestration_sender"])
            else:
                if native:
                    raise _NativeSearchIncomplete
    except _NativeSearchIncomplete:
        raise
    except Exception as exc:  # noqa: BLE001 — a failed search never grants consent
        logger.warning("Could not search old model naming for %s", session_id, exc_info=True)
        if native:
            raise _NativeSearchIncomplete from exc
        return None
    if time.monotonic() >= deadline:
        if native:
            raise _NativeSearchIncomplete
        return None
    return plain_evidence


def user_texts(session_id: str) -> List[str]:
    """Same-principal typed messages inside the bounded launch-chain window."""
    return [row["text"] for row in _user_evidence(session_id)]


# ---------------------------------------------------------------------------
# What the owner saved
# ---------------------------------------------------------------------------

# The roster's block of saved routing (see routing_block).
ROUTING_BUDGET = 1200
ROUTING_HEADER = ("Saved owner model routing (the host accepts models these name; "
                  "pick per job and pass model):")
# (memory id, revision, catalog key) -> models it names; memory text and
# revision change together, so a correction is a new key.
_ROUTING_CACHE: Dict[Tuple[str, int, int], Tuple[str, ...]] = {}
_ROUTING_CACHE_LIMIT = 2048


def memory_names(model: str, text: str,
                 catalog: Optional[Dict[str, Tuple[str, ...]]] = None) -> bool:
    """Whether saved ``text`` names ``model`` outside a negated clause."""
    from app.core.model_registry import model_values

    return named_by_user(model, [text] if model in model_values() else affirmed_clauses(text), catalog)


def _memory_scope(row: Dict[str, Any], cwd: Optional[str] = None) -> Optional[str]:
    """The project key the chat's memories are scoped to (the one
    ``fluid_memory.session_memory`` uses), or None when only global facts
    apply: never the server's own working directory."""
    project = row.get("project_v2_id") or row.get("project_id")
    if project:
        return f"project:{project}"
    where = cwd or row.get("worktree_path")
    if not where:
        return None
    from fluid.codemode.skills import project_key_for

    return project_key_for(where)


def _live_cwd(session_id: str) -> Optional[str]:
    """Where the calling chat runs now: what scopes a chat without a project."""
    from app.core.session_pool import get_session_pool

    adapter = getattr(get_session_pool().peek(session_id), "adapter", None)
    cwd = getattr(getattr(adapter, "_options", None), "cwd", None)
    return str(cwd) if isinstance(cwd, (str, os.PathLike)) else None


def routing_text(entry: Any) -> str:
    """What of a saved memory may name a model: all of it, or of the owner's own
    standing message the sentences that give lasting leave. Nothing when the
    rest of that message names a model too: which one lasts is then a guess."""
    from fluid.codemode import standing

    if not standing.is_key(entry.id):
        return entry.text
    given = standing.leave(entry.text)
    catalog = _catalog()
    rest = " ".join(s for s in standing.sentences(entry.text) if s not in given)
    if rest and any(memory_names(model, rest, catalog) for model in catalog):
        return ""
    return " ".join(given)


def owner_memories(session_id: str, cwd: Optional[str] = None) -> List[Any]:
    """The live saved memories that may route ``session_id``'s starts, most
    useful first (:func:`fluid.codemode.facts.usefulness`).

    The chat's principal's store (the owner's, or an API user's own), read in
    one snapshot. Only facts saved at the user's request count; see the
    module docstring for the full screen. Never raises and never creates a
    store.
    """
    try:
        from app.core.api_user_scope import session_api_user_id
        from app.core.fluid_memory import owner_root, store_for_owner
        from app.db import database
        from fluid.codemode.facts import is_superseded, usefulness, visible_on
        from fluid.codemode import standing
        from fluid.context.screening import screen_findings

        row = database.get_session(session_id)
        if not row:
            return []
        principal = session_api_user_id(row)
        owner = f"api:{principal}" if principal else "local"
        from fluid.codemode.facts import store_exists
        if not store_exists(owner_root(owner)):
            return []
        store = store_for_owner(owner)
        project = _memory_scope(row, cwd or _live_cwd(session_id))
        scopes = {"global", project} - {None}
        doc = store._facts.snapshot()
        local = doc["store_id"]
        live = [entry for entry in doc["entries"]
                if entry.get("protected") is True
                # Old "both stand" answers (the retired conflict review) are
                # Recall-only, never routing authority.
                and not str(entry.get("key") or "").startswith("memory.coexist.")
                and entry.get("provenance", "session") != "tool"
                and not is_superseded(entry) and not entry.get("conflicted")
                and not entry.get("retired_at")
                and visible_on(entry, local)
                and entry.get("scope", "global") in scopes
                and isinstance(entry.get("text"), str) and entry["text"].strip()
                and not screen_findings(entry["text"])]
        live.sort(key=lambda entry: (-usefulness(entry), str(entry.get("id"))))
        # The owner's own standing messages first; each may route by the
        # sentence that gives lasting leave only (see routing_text).
        allowed = [standing.as_entry(grant) for grant in standing.live(store._facts, project)]
        return [store._facts._entry(entry) for entry in allowed + live]
    except Exception:  # noqa: BLE001 — an unreadable store authorizes nothing
        logger.warning("Could not read saved model routing for %s", session_id, exc_info=True)
        return []


def remembered_by_owner(session_id: str, model: str) -> Optional[Any]:
    """The saved owner memory that names ``model`` for this chat, or None."""
    catalog = _catalog()
    for entry in owner_memories(session_id):
        if memory_names(model, routing_text(entry), catalog):
            return entry
    return None


def _routed_models(entry: Any, catalog: Dict[str, Tuple[str, ...]], catalog_key: int) -> Tuple[str, ...]:
    """Every catalog model ``entry`` names positively (cached per revision)."""
    key = (str(entry.id), int(entry.revision or 0), catalog_key)
    cached = _ROUTING_CACHE.get(key)
    if cached is not None:
        return cached
    clauses = affirmed_clauses(routing_text(entry))
    joined = "".join(token for clause in clauses for token in _tokens(clause))
    named = []
    if joined:
        for model, spelled in catalog.items():
            # Cheap screen first: any full name or distinctive word of the
            # model must appear in the clauses' run of words.
            if not any(token in joined for name in spelled for token in _tokens(name)):
                continue
            if memory_names(model, routing_text(entry), catalog):
                named.append(model)
    if len(_ROUTING_CACHE) >= _ROUTING_CACHE_LIMIT:
        _ROUTING_CACHE.clear()
    _ROUTING_CACHE[key] = result = tuple(named)
    return result


def routing_block(session_id: Optional[str], cwd: Optional[str] = None,
                  budget: int = ROUTING_BUDGET) -> str:
    """The roster's "Saved owner model routing" block, or "" when no saved
    memory names an eligible model. At most ``budget`` characters, most
    useful memory first; a memory that does not fit is left out whole
    (only a first one longer than the budget is cut, with an ellipsis)."""
    if not session_id:
        return ""
    entries = owner_memories(session_id, cwd)
    if not entries:
        return ""
    catalog = _catalog()
    catalog_key = hash(tuple(sorted(catalog.items())))
    lines: List[str] = []
    used = len(ROUTING_HEADER)
    for entry in entries:
        if not _routed_models(entry, catalog, catalog_key):
            continue
        line = "- [" + str(entry.id) + "] " + " ".join(entry.text.split())
        if used + 1 + len(line) > budget:
            if lines:
                continue
            line = line[:max(0, budget - used - 2)].rstrip() + "…"
        lines.append(line)
        used += 1 + len(line)
    return "\n".join([ROUTING_HEADER, *lines]) if lines else ""


# ---------------------------------------------------------------------------
# The decision
# ---------------------------------------------------------------------------

# Durable receipts are already-answered interactions, never pending prompts.
# This kind is distinct from a permission rule and is written only after the
# real ModelSwitch permission path returns Allow.
_APPROVAL_KIND = "model_switch_approval"
_NAMED_KIND = "model_switch_named"
RECEIPT_KINDS = (_APPROVAL_KIND, _NAMED_KIND)


def _named_id(chat_id: str, model: str) -> str:
    import json

    return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([_NAMED_KIND, chat_id, model])))


def _receipt(chat_id: str, model: str, kind: str, owner_turn: Optional[str] = None) -> dict:
    from app.core.api_user_scope import viewer_api_user_id
    from app.db import interactions

    try:
        receipt_id = (_named_id(chat_id, model) if kind == _NAMED_KIND
                      else _approval_id(chat_id, model, owner_turn))
        row = interactions.get_interaction(receipt_id) or {}
        payload = row.get("payload") or {}
        if (row.get("session_id") == chat_id and row.get("kind") == kind
                and row.get("state") == "answered" and row.get("answer") == {"decision": "allow"}
                and isinstance(payload, dict) and payload.get("model") == model
                and payload.get("api_user_id") == viewer_api_user_id(chat_id)):
            return payload
    except Exception:  # noqa: BLE001 — missing evidence never grants a switch
        logger.warning("Could not read model consent for %s", chat_id, exc_info=True)
    return {}


def _has_named(chat_id: str, model: str) -> bool:
    from app.core.model_registry import model_values

    payload = _receipt(chat_id, model, _NAMED_KIND)
    return (payload.get("source") == "own_message" and bool(payload.get("turn_id"))
            and bool(payload.get("session_id")) and (model not in model_values()
            or named_by_user(model, [payload.get("text", "")])))


def _remember_named(chat_id: str, model: str, evidence: Dict[str, Any]) -> bool:
    from app.core.model_registry import model_values

    payload = {k: evidence[k] for k in ("turn_id", "session_id", "api_user_id")}
    payload.update(model=model, source="own_message")
    if model in model_values():
        payload["text"] = evidence.get("text", "")
    return _save_receipt(_named_id(chat_id, model), chat_id, _NAMED_KIND, payload)


def _approval_id(chat_id: str, model: str, owner_turn: Optional[str] = None) -> str:
    import json

    key = [_APPROVAL_KIND, chat_id, model] + ([owner_turn] if owner_turn else [])
    return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(key)))


def _has_approval(chat_id: str, model: str, owner_turn: Optional[str] = None) -> bool:
    from app.core.api_user_scope import viewer_api_user_id

    return _receipt(chat_id, model, _APPROVAL_KIND, owner_turn) == {
        "model": model, "api_user_id": viewer_api_user_id(chat_id)}


def _remember_approval(chat_id: str, model: str, owner_turn: Optional[str] = None) -> bool:
    from app.core.api_user_scope import viewer_api_user_id

    return _save_receipt(_approval_id(chat_id, model, owner_turn), chat_id, _APPROVAL_KIND,
                         {"model": model, "api_user_id": viewer_api_user_id(chat_id)})


def _save_receipt(receipt_id: str, chat_id: str, kind: str, payload: dict) -> bool:
    """Atomically save an already-answered receipt, never a pending prompt."""
    import json
    from app.db.base import get_db
    from app.db.session_events import notify_session_write

    try:
        with get_db() as conn:
            conn.cursor().execute(
                "INSERT INTO pending_interactions "
                "(id, session_id, kind, payload, state, answer, answered_at) "
                "VALUES (%s, %s, %s, %s, 'answered', %s, NOW()) "
                "ON CONFLICT (id) DO UPDATE SET payload=EXCLUDED.payload, "
                "state=EXCLUDED.state, answer=EXCLUDED.answer, answered_at=EXCLUDED.answered_at",
                (receipt_id, chat_id, kind, json.dumps(payload), json.dumps({"decision": "allow"})))
        notify_session_write(chat_id, "pending_interactions")
        return True
    except Exception:  # noqa: BLE001 — do not claim durable consent was saved
        logger.exception("Could not save model consent for %s", chat_id)
        return False


def _refusal(model: str, baseline: Optional[str], why: str) -> str:
    instead = label(baseline) if baseline else "the default"
    return (
        f"Not started on {label(model)}: {why} Running on a model other than {instead} "
        "needs the user to ask for that model. Omit model to use "
        + (f"{instead} (the agent's own model, else the subagent default)." if baseline
           else "the agent's own model or the subagent default.")
        + " Never retry with a different model the user did not name."
    )


async def confirm(session_id: str, profile_id: Optional[str], *, model: str,
                  baseline: Optional[str], action: str) -> Optional[str]:
    """The consent source, or None for an unchanged, unqualified baseline.

    See :func:`accept`, which also names the memory that accepted it.
    """
    accepted = await accept(session_id, profile_id, model=model, baseline=baseline, action=action)
    return accepted.source if accepted is not None else None


def _accepted_note(model: str, memory_id: str) -> str:
    from app.core.query_options import decode_provider_model

    decoded = decode_provider_model(model)
    return f"model {decoded[1] if decoded else model} accepted: owner memory {memory_id}"


async def _approval_lookup(fn, *args):
    """``fn(*args)`` off the loop, or a retryable refusal when it fails.

    A failed lookup refuses instead of guessing: ``None`` is the owner's own
    scope, so substituting it could reuse the owner's approval for a key's chat.
    """
    import asyncio

    try:
        return await asyncio.to_thread(fn, *args)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Model approval lookup failed: %s", type(exc).__name__)
        raise PermissionError(
            "Could not check who approved this model right now; nothing was started. "
            "Try again in a moment.") from exc


async def _approval_scope(chat_id: Optional[str]) -> Optional[str]:
    """The API user an approval belongs to, or a retryable refusal."""
    from app.core.api_user_scope import viewer_api_user_id

    return await _approval_lookup(viewer_api_user_id, chat_id)


async def accept(session_id: str, profile_id: Optional[str], *, model: str,
                 baseline: Optional[str], action: str) -> Optional[Acceptance]:
    """How the user asked for ``model``: named, remembered or approved.

    None for an unchanged baseline with complete, unqualified native history.
    A same-family retry still needs agreement after a pin or an incomplete scan.

    ``action`` completes "Do you want me to ..." in the owner's prompt, e.g.
    "start the chat “Review” on GPT-6 Astra (Lane) instead of Opus".
    Raises ``PermissionError`` with the refusal when the user did not ask.
    """
    import asyncio

    from app.core.model_registry import model_values

    key = (await _approval_lookup(chat_of, session_id), model)
    if is_claude_api_model(model):
        # Billed to the key: the chat already on it (the owner's own pick) or
        # the owner's Yes in a prompt. No message, memory or saved naming
        # receipt counts (see named_by_user).
        if model == baseline:
            return None
        cache_key = (*key, await _approval_scope(key[0]))
        if cache_key in _APPROVED:
            return Acceptance(APPROVED)
        if await asyncio.to_thread(_has_approval, *key):
            _APPROVED.add(cache_key)
            return Acceptance(APPROVED)
        return Acceptance(await _approve(session_id, profile_id, model=model, baseline=baseline,
                                         action=action, cache_key=cache_key, key=key))
    native = model in model_values()
    try:
        evidence = await asyncio.to_thread(_find_named, session_id, model) if native else None
    except _NativeSearchIncomplete:
        # An unseen newer pin may supersede any saved routing or old approval.
        # This answer covers only this attempt, not another incomplete search.
        cache_key = (*key, "incomplete", await _approval_scope(key[0]))
        return Acceptance(await _approve(session_id, profile_id, model=model, baseline=baseline,
            action=action, cache_key=cache_key, key=key, incomplete=True))
    qualified = evidence is not None and not named_by_user(model, [evidence.get("text", "")])
    if model == baseline and not qualified:
        # A saved version request also needs agreement before a family retry.
        # A newer plain owner message still takes precedence over saved routing.
        if not native or evidence or not any(_family_consent(model, routing_text(entry)) is False
                for entry in await asyncio.to_thread(owner_memories, session_id)):
            return None
    if qualified:
        # A fresh pin supersedes every older source, including a previous Yes.
        # Approval for this request survives restart, not a later version request.
        key = (*key, evidence["turn_id"])
    cache_key = (*key, await _approval_scope(key[0]))
    if cache_key in _APPROVED:
        return Acceptance(APPROVED)
    if await asyncio.to_thread(_has_approval, *key):
        _APPROVED.add(cache_key)
        return Acceptance(APPROVED)
    if not qualified:
        if await asyncio.to_thread(_has_named, *key):
            return Acceptance(NAMED)
        if not native:
            evidence = await asyncio.to_thread(lambda: _find_named(session_id, model, older=False))
        if not evidence:
            # Read fresh on every start: corrected memory stops authorizing at once.
            memory = await asyncio.to_thread(remembered_by_owner, session_id, model)
            if memory is not None:
                note = _accepted_note(model, memory.id)
                logger.info("%s (session %s)", note, session_id)
                return Acceptance(REMEMBERED, memory_id=str(memory.id), note=note)
            if not native:
                evidence = await asyncio.to_thread(lambda: _find_named(session_id, model, recent=False))
        if evidence:
            await asyncio.to_thread(_remember_named, *key, evidence)
            return Acceptance(NAMED)
    return Acceptance(await _approve(session_id, profile_id, model=model, baseline=baseline,
                                     action=action, cache_key=cache_key, key=key, check_memory=native and not evidence))


async def _approve(session_id: str, profile_id: Optional[str], *, model: str,
                   baseline: Optional[str], action: str, cache_key: Tuple[Any, ...],
                   key: Tuple[str, ...], check_memory: bool = False,
                   incomplete: bool = False) -> str:
    """:data:`APPROVED` from the owner's prompt (shared by concurrent starts),
    else ``PermissionError`` with the refusal."""
    import asyncio

    why = ("no owner message named it and no applicable chat approval was found" if model.startswith("prov:")
           else "the current model request did not establish consent and no applicable chat approval was found")
    if is_claude_api_model(model):
        why = ("Claude API models bill the saved Anthropic API key, so only the owner's Yes at a prompt "
               "starts one (naming the model in a message is not enough)")
    if incomplete:
        why = ("the model history search failed, omitted oversized text, or exceeded its five-second budget; "
               "a fresh owner answer is required")
    if check_memory and any(_family_consent(model, routing_text(entry)) is False
            for entry in await asyncio.to_thread(owner_memories, session_id)):
        why = (f"a saved memory mentioned {label(model)} but was not honored; "
               f'the owner must reword it using plain wording such as "Use {label(model)} for reviews."')
    while cache_key not in _APPROVED:
        pending = _ASKING.get(cache_key)
        if pending is None:
            break
        # The same switch is already being asked: share that one answer.
        outcome = await asyncio.shield(pending)
        if outcome is None:
            continue  # that prompt was abandoned before an answer
        if outcome == APPROVED:
            return APPROVED
        raise PermissionError(_refusal(model, baseline, f"{why}; {outcome}"))
    if cache_key in _APPROVED:
        return APPROVED
    future = asyncio.get_running_loop().create_future()
    _ASKING[cache_key] = future
    outcome = None
    try:
        outcome = await _ask_owner(session_id, profile_id, model=model, baseline=baseline, action=action)
        if outcome == APPROVED and not incomplete:
            if await asyncio.to_thread(_remember_approval, *key):
                _APPROVED.add(cache_key)
            else:
                outcome = "the approval could not be saved; nothing was started."
    finally:
        _ASKING.pop(cache_key, None)
        if not future.done():
            future.set_result(outcome)
    if outcome != APPROVED:
        raise PermissionError(_refusal(
            model, baseline,
            f"{why}; {outcome}"))
    return APPROVED


async def _ask_owner(session_id: str, profile_id: Optional[str], *, model: str,
                     baseline: Optional[str], action: str) -> str:
    """:data:`APPROVED`, else why not ("the owner declined the switch.")."""
    question = action[0].upper() + action[1:] + "?"
    return await prompt_owner(
        session_id, profile_id, tool_name=PROMPT_TOOL, thing="switch",
        tool_input={"model": model, "instead_of": baseline, "model_switch": action},
        request_id=f"model-switch-{uuid.uuid4().hex[:12]}",
        question=question, display_name="Switch model",
        reason=("The agent asked for a model you did not name in this chat. "
                "A yes covers this model for this chat, including after app restarts."))


async def prompt_owner(session_id: str, profile_id: Optional[str], *, tool_name: str,
                       tool_input: Dict[str, Any], request_id: str, question: str,
                       display_name: str, reason: str, thing: str) -> str:
    """Ask the owner one question on the permission prompt, in every mode and
    past every saved rule: :data:`APPROVED`, else why not ("the owner declined
    the <thing>."). Shared with :mod:`app.core.agent_usage_reset`."""
    import asyncio

    from app.core import provider_agent_approvals
    from app.core.agent_types import PermissionResultAllow
    from app.core.permission_handler import permission_handler

    async def _no_origin_socket(_event: Dict[str, Any]) -> None:
        return None  # request_permission fans the prompt out to the owner's devices

    kwargs = {
        "request_id": request_id,
        "session_id": session_id,
        "profile_id": profile_id or "",
        "tool_name": tool_name,
        "tool_input": tool_input,
        "broadcast_func": _no_origin_socket,
        "title": question,
        "display_name": display_name,
        "description": question,
        "decision_reason": reason,
        "skip_saved_rules": True,
    }
    try:
        result = await provider_agent_approvals.route_permission(kwargs, permission_handler.request_permission)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 — a failed prompt never approves
        logger.exception("%s prompt failed for %s", tool_name, session_id)
        result = None
    if isinstance(result, PermissionResultAllow) or getattr(result, "behavior", None) == "allow":
        return APPROVED
    message = str(getattr(result, "message", "") or "")
    from app.core.owner_confirm import NOT_RUN_YET

    if message == NOT_RUN_YET:
        # The owner sent another message instead of answering; the request
        # stays open in the chat (#523). Not a decline.
        return ("the owner has not answered yet and sent another message meanwhile. " + NOT_RUN_YET)
    if message.startswith("Owner away") or "away" in message.casefold():
        return f"the owner is away, so no approval prompt was shown and the {thing} was refused."
    if "timed out" in message:
        return "the owner did not answer the prompt."
    if result is None:
        return "the owner could not be asked."
    return f"the owner declined the {thing}."


# ---------------------------------------------------------------------------
# Run settings
# ---------------------------------------------------------------------------

def settings_for_model(model: str, provider_id: Optional[str], *, effort: Any = None,
                       context_window: Any = None, fast: Any = None) -> Dict[str, Any]:
    """The inherited run settings that still apply to ``model``.

    Effort is fitted to the nearest supported level. Unsupported context
    windows and fast mode are dropped instead of sending a setting the
    provider would reject. The context window is the user's Standard cap or
    Extended choice, so it is first fitted to the new model the way a Task
    worker's is (a GPT 272K "standard" becomes Claude's 200K).
    """
    from app.core.model_effort import clamp_effort
    from app.core.model_registry import is_offered_context_window
    from app.core.provider_agent import worker_context_window
    from app.core.provider.harness_adapter import _decide_provider_kind
    from app.core.provider.types import SessionOptions
    from app.core.query_options import decode_provider_model
    from app.db.model_providers import resolve_model_provider

    decoded = decode_provider_model(model)
    bare = decoded[1] if decoded else model
    provider = resolve_model_provider(provider_id) if provider_id else None
    route = _decide_provider_kind(SessionOptions(
        model=bare, extra={"provider_id": provider_id} if provider_id else {}))
    window = worker_context_window(context_window, provider_id, bare)
    return {
        "effort": clamp_effort(effort, bare, provider, route=route),
        "context_window": (window if window
                           and is_offered_context_window(window, bare, provider) else None),
        "fast": fast if not fast or route in ("delegated", "openai_responses") else None,
    }


# GPT-5 and versioned GPT-6 models, including the named ChatGPT variants: the
# same rule as the composer's toggle (frontend ``isFastModeCapable``).
_FAST_OPENAI_MODEL = re.compile(r"^(?:gpt-5|gpt-6(?:\.\d+)*(?:-(?:astra|sol|luna|terra))?$)", re.I)


def fast_mode_supported(model: Optional[str], provider_id: Optional[str]) -> bool:
    """Whether fast mode applies to ``model`` on ``provider_id``.

    The rule the composer uses to offer the toggle: an Opus model on the
    Claude CLI (its ``fastMode`` setting), or a GPT-5/GPT-6 model on the
    OpenAI Responses lane (``service_tier: priority``). Every other model, and
    an unknown one, is False. Used when fast mode is inherited rather than
    picked, so a subagent on such a model keeps its own setting.
    """
    from app.core.model_registry import get_model_family
    from app.core.provider.harness_adapter import _decide_provider_kind
    from app.core.provider.types import SessionOptions
    from app.core.query_options import decode_provider_model

    model = (model or "").strip()
    if not model:
        return False
    decoded = decode_provider_model(model)
    if decoded:
        provider_id, model = decoded
    try:
        route = _decide_provider_kind(SessionOptions(
            model=model, extra={"provider_id": provider_id} if provider_id else {}))
    except Exception:  # noqa: BLE001 — an unresolvable route cannot run fast
        logger.debug("fast mode: could not resolve the route for %s", model, exc_info=True)
        return False
    if route == "openai_responses":
        return bool(_FAST_OPENAI_MODEL.match(model))
    if route == "delegated":
        return get_model_family(model) == "opus"
    return False


def ultrafast_supported(model: Optional[str], provider_id: Optional[str]) -> bool:
    """Whether Ultrafast applies to ``model`` on ``provider_id``.

    Only on the OpenAI Responses lane, and only where the bound row offers it
    (:func:`app.core.model_speed.ultrafast_supported_for_row`). The delegated
    CLI and every other route have none. Used when a speed is inherited rather
    than picked, so a subagent that cannot run Ultrafast takes Fast instead.
    """
    from app.core.model_speed import ultrafast_supported_for_row
    from app.core.provider.harness_adapter import _decide_provider_kind
    from app.core.provider.types import SessionOptions
    from app.core.query_options import decode_provider_model
    from app.db.model_providers import resolve_model_provider

    model = (model or "").strip()
    if not model:
        return False
    decoded = decode_provider_model(model)
    if decoded:
        provider_id, model = decoded
    if not provider_id:
        return False
    try:
        route = _decide_provider_kind(SessionOptions(model=model, extra={"provider_id": provider_id}))
        if route != "openai_responses":
            return False
        return ultrafast_supported_for_row(resolve_model_provider(provider_id), model)
    except Exception:  # noqa: BLE001 — an unresolvable row cannot run Ultrafast
        logger.debug("ultrafast: could not resolve the row for %s", model, exc_info=True)
        return False

"""Standing permission: what the owner said once that still holds.

Everything else in memory is an agent's sentence about the owner, and an agent
must never be able to write itself a permission. So a standing permission is
the owner's whole message, word for word, in a record of its own:

* The learner only points at words (``<permission quote="..."/>``). The harness
  finds the message in the chat's journal, where the host recorded who wrote it
  (``reflection.owner_wrote``), and keeps all of it, so no condition is lost. A
  message too long to keep whole is not kept.
* :func:`is_standing` must read it as lasting leave. Whatever it cannot place is
  not, and the agent asks as before. Neither is part of a message, such as a
  question-card answer: what it answers is missing.
* It holds in the project it was said in, unless it names every project.
* The key is a digest of text and scope. Text changed by anything that does not
  know about these records (an older worker, an edit) no longer matches, and
  the record counts for nothing.
* A later message of the owner ends it (``<permission ends="m1" .../>``).

It tells an agent what the owner wants without asking again. Permission
prompts, the Vault and every other host gate do not read it; the model check
(``app.core.model_override``) does, as for any memory the owner asked for.
"""
from __future__ import annotations

import hashlib
import re
import time
from typing import Any, Iterable

KEY_PREFIX = "grant."
MAX_CHARS = 600
MAX_LIVE = 24
#: The host ends the typed part of a longer message with this (app.core.owner_words).
PART_MARK = "[…]"
PROMPT_CHARS = 3_000
WHEN = "When deciding whether to ask the owner first"
HEADING = "# What the owner allowed"
INTRO = ("The owner's own messages, word for word, newest first. Each still stands: it counts as the "
         "owner asking for exactly what it says, on the conditions it names, so do not ask again for "
         "that. What he says in this chat wins. Permission prompts, the Vault and safety rules apply "
         "as always, and no other saved text grants permission.")

_TAG = re.compile(r'<permission((?:\s+[a-z_]+="[^"]*")+)\s*/?>')
_ATTR = re.compile(r'([a-z_]+)="([^"]*)"')

# Words in the message that are not the owner's: code, a reply quote, anything
# in quotation marks. One of them and the message is not kept.
_QUOTED = re.compile(r"`|^[ \t]*>|[\"“”«»]|(?<!\w)['‘][^'’\n]{2,}['’](?!\w)", re.MULTILINE)
_REPORTED = re.compile(r"\b(said|says|saying|told|suggest(s|ed|ion)?|wrote|writes|recommend(s|ed)?|claim(s|ed)?)\b")

_ASK = r"(ask(ing)?|wait(ing)?|confirm(ing|ation)?|permission|approval|check(ing)? (in )?with me)"
_LEAD = re.compile(
    r"^(?:(?:ok(?:ay)?|yes|yeah|yep|no(?! need)|nah|sure|please|also|and|so|just|hey|btw|by the way|again|"
    r"(?:in|for) (?:this|every|all|any) (?:project|repo)s?)[,:]?\s+)+")
# "don't ask me", "stop asking", "you don't need to keep asking", "no need to confirm".
_RELEASE = re.compile(
    r"^(?:(?:you|agents)\s+)?(?:don'?t|do not|never|stop|quit|no need|needn'?t)\s+"
    r"(?:(?:to|need|have to|keep|even|ever|bother|always)\s+)*" + _ASK + r"\b")
# An instruction, not a remark: "you can merge", "always use", "merge ... without asking".
_TELLS = re.compile(
    r"^(?:(?:you|agents) (?:can|may|should)\s|i want you to\s|(?!(?:i|i'm|i've|it|it's|that|that's|this|these|"
    r"those|he|she|they|we|you|agents|why|what|when|how|who|if|did|does|do|is|are|was|were|the|a|an|my|your)\b))")
_LASTING = re.compile(r"\b(always|whenever|any ?time|every ?time|each time|from now on|going forward|"
                      r"in (the )?future|as soon as|automatically|by default)\b")
_WITHOUT = re.compile(r"\bwithout\s+(\w+\s+){0,2}" + _ASK + r"\b")
_LIMITED = re.compile(r"\b(don'?t|do not|never|not|no longer|stop|quit|can'?t|cannot|won'?t|shouldn'?t|mustn'?t|"
                      r"isn'?t|aren'?t|unless|except|forbidden|prohibited|banned|hate|dislike|annoying|tired of)\b")
# One answer, or one piece of work.
_ONCE = re.compile(r"\b((this|that) (time|once|one|review|pr|pull request|task|chat|branch|change|fix|build|"
                   r"release|commit|file|issue|job|run)|just once|only once|for now|(?<!from )now|today|tonight)\b")
_ALL_PROJECTS = re.compile(r"\b(every|all|any|each)( of)?( my| the)? (projects?|repos?|repositor(y|ies))\b|\beverywhere\b")


def is_key(key: Any) -> bool:
    return isinstance(key, str) and key.startswith(KEY_PREFIX)


def key_for(text: str, scope: str) -> str:
    return KEY_PREFIX + hashlib.sha256(f"{scope}\n{text}".encode()).hexdigest()[:32]


def _get(entry: Any, name: str, default: Any = None) -> Any:
    return entry.get(name, default) if isinstance(entry, dict) else getattr(entry, name, default)


def is_grant(entry: Any) -> bool:
    """Whether ``entry`` is a standing permission exactly as it was kept."""
    text, scope = _get(entry, "text"), _get(entry, "scope") or "global"
    return (isinstance(text, str) and _get(entry, "protected") is True
            and _get(entry, "key") == key_for(text, scope))


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]


def is_standing(message: Any) -> bool:
    """Whether the owner's ``message`` gives lasting leave to act: one of its
    sentences tells the agent to go ahead from now on, and nothing in it is
    somebody else's words. Errs towards no."""
    raw = str(message or "")
    if not raw.strip() or PART_MARK in raw or _QUOTED.search(raw):
        return False
    text = " ".join(raw.replace("’", "'").lower().split())
    return not _REPORTED.search(text) and any(_gives_leave(s) for s in _sentences(text))


def _gives_leave(sentence: str) -> bool:
    if sentence.endswith("?") or _ONCE.search(sentence):
        return False
    sentence = _LEAD.sub("", sentence)
    if _RELEASE.search(sentence):
        return True
    return bool((_LASTING.search(sentence) or _WITHOUT.search(sentence)) and _TELLS.search(sentence)
                and not _LIMITED.search(sentence)
                and (_WITHOUT.search(sentence) or not re.search(r"\b" + _ASK + r"\b", sentence)))


def message_with(quote: Any, entries: Iterable[dict]) -> dict | None:
    """The newest message the owner wrote that holds the words ``quote``."""
    from fluid.codemode.reflection import owner_wrote

    words = str(quote or "").split()
    if len(" ".join(words)) < 8:
        return None
    pattern = re.compile(r"(?<!\w)" + r"\s+".join(map(re.escape, words)) + r"(?!\w)", re.IGNORECASE)
    found = [e for e in entries if e.get("kind") == "user" and owner_wrote(e) and pattern.search(str(e.get("text") or ""))]
    return max(found, key=lambda e: float(e.get("ts") or 0), default=None)


def live(entries: Iterable[Any], project: str | None) -> list[Any]:
    """The standing permissions that hold in ``project``, newest first."""
    from fluid.codemode.facts import is_superseded
    from fluid.context.screening import screen_findings

    held = [e for e in entries if is_grant(e) and _get(e, "scope") in ("global", project)
            and not is_superseded(e) and not _get(e, "conflicted") and not screen_findings(_get(e, "text"))]
    return sorted(held, key=lambda e: -float(_get(e, "created_at") or 0))[:MAX_LIVE]


def render_section(entries: Iterable[Any], project: str | None) -> str | None:
    """The prompt section, or None. What does not fit is left out whole: the
    agent then asks."""
    lines, room = [], PROMPT_CHARS
    for entry in live(entries, project):
        said = time.strftime("%Y-%m-%d", time.gmtime(float(_get(entry, "created_at") or 0)))
        line = f"- {said}: \"{_get(entry, 'text')}\""
        if len(line) < room:
            room -= len(line) + 1
            lines.append(line)
    return f"{HEADING}\n{INTRO}\n\n" + "\n".join(lines) if lines else None


def learner_lines(store: Any, project: str | None) -> list[str]:
    """The permissions a reflection may end, for its prompt."""
    held = live(store.memories(), project)
    return ["", "## Standing permissions (the owner's own messages)",
            *(f"[{m.id}] {m.text}" for m in held)] if held else []


def apply_output(store: Any, text: str, entries: list[dict], project: str | None,
                 errors: list[str]) -> list[str]:
    """Keep and end the permissions a reflection points at; the change names.
    Ends are applied last: in doubt, the agent asks."""
    tags = [dict(_ATTR.findall(m.group(1))) for m in _TAG.finditer(text or "")][:5]
    changed = []
    for tag in sorted(tags, key=lambda t: "ends" in t):
        said = message_with(tag.get("quote"), entries)
        label = f"permission {str(tag.get('quote'))[:30]!r}"
        if said is None:
            errors.append(f"{label}: not in a message the owner wrote")
            continue
        try:
            if "ends" in tag:
                changed += _end(store, tag["ends"], said, project)
            else:
                changed += _keep(store, said, project)
        except ValueError as exc:
            errors.append(f"{label}: {exc}")
    return changed


def _keep(store: Any, said: dict, project: str | None) -> list[str]:
    body = " ".join(str(said.get("text") or "").split())
    if len(str(said.get("text") or "")) > MAX_CHARS:  # as journaled: a longer one may be cut
        raise ValueError("the message is too long to keep whole")
    if not is_standing(said.get("text")):
        raise ValueError("the message gives no clear lasting permission")
    from fluid.context.screening import screen_findings

    if screen_findings(body):
        raise ValueError("the message matches an injection pattern")
    here = said.get("project") or project
    scope = "global" if not here or _ALL_PROJECTS.search(body.lower()) else here
    key = key_for(body, scope)
    if any(m.key == key for m in store.memories()):
        return []
    at = float(said.get("ts") or 0)
    if any(t.get("key") == key and float(t.get("deleted_at") or 0) >= at
           for t in store._facts.snapshot()["tombstones"]):
        raise ValueError("the owner ended it after saying this")
    # restore: saying it again after ending it is the owner asking for it again.
    saved = store.save_memory(body, scope=scope, provenance="user", protected=True, restore=True, key=key, when=WHEN)
    return [f"permission:{saved.id}"]


def _end(store: Any, memory_id: str, said: dict, project: str | None) -> list[str]:
    held = next((m for m in live(store.memories(), project) if m.id == memory_id), None)
    if held is None:
        raise ValueError(f"{memory_id} is not a standing permission here")
    if float(said.get("ts") or 0) <= float(held.created_at or 0) and " ".join(
            str(said.get("text") or "").split()) == held.text:
        raise ValueError("the same message cannot end it")
    # purge_evidence=False: what else this chat teaches is still to be learned.
    store.delete_memory(held.id, explicit=True, purge_evidence=False)
    return [f"ended-permission:{held.id}"]

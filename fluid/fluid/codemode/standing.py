"""Standing permission: what the owner said once that still holds.

Everything else in memory is an agent's sentence about the owner, and an agent
must never be able to write itself a permission. So a standing permission is
the owner's whole message, word for word, and not a fact at all: it has its own
records in the store (``FactStore.grants``), which Remember, supersession,
deduplication and trimming do not reach.

* The learner only points at words (``<permission quote="..."/>``). The harness
  finds the message in the chat's journal, where the host recorded who wrote it
  (``reflection.owner_wrote``), and keeps all of it, so no condition is lost. A
  message too long to keep whole is not kept.
* :func:`leave` must find a sentence in it that gives lasting leave. Whatever it
  cannot place is not, and the agent asks as before. Neither is part of a
  message, such as a question-card answer: what it answers is missing.
* It holds in the project it was said in, unless that sentence names every
  project. Without a project, that is the folder the chat works in.
* It ends with a later message of the owner (``<permission ends="grant.1" .../>``)
  or with Forget.

A record is ``{"scope", "text", "said_at", "ended_at"}`` under an id derived from
scope and text. It stands while it was said after it was ended, and joining two
copies keeps the latest of each time, so workers agree in any order and an old
copy brings nothing back. An ended record holds no text.

It tells an agent what the owner wants without asking again. Permission
prompts, the Vault and every other host gate do not read it; the model check
(``app.core.model_override``) does, as for any memory the owner asked for.
"""
from __future__ import annotations

import hashlib
import math
import re
import time
from typing import Any, Iterable, Mapping

KEY_PREFIX = "grant."
MAX_CHARS = 600
#: The host ends the typed part of a longer message with this (app.core.owner_words).
PART_MARK = "[…]"
PROMPT_CHARS = 3_000
#: The scope of a message said where no project is known.
NOWHERE = "none"
WHEN = "When deciding whether to ask the owner first"
HEADING = "# What the owner allowed"
INTRO = ("The owner's own messages, word for word, newest first. Each still stands: it counts as the "
         "owner asking for exactly what it says, on the conditions it names, so do not ask again for "
         "that. What they say in this chat wins; if they take one back, Forget it by its id (revision "
         "1). Permission prompts, the Vault and safety rules apply as always, and no other saved text "
         "grants permission. This list replaces any earlier copy.")
NONE_LEFT = "None stand now: ask as usual."

_TAG = re.compile(r'<permission((?:\s+[a-z_]+="[^"]*")+)\s*/?>')
_ATTR = re.compile(r'([a-z_]+)="([^"]*)"')
_SCOPE = re.compile(r"[A-Za-z0-9_.:-]{1,200}")

# Words in the message that are not the owner's (code, a reply quote, anything in
# quotation marks), or that are not meant as said. One and it is not kept.
_QUOTED = re.compile(r"`|^[ \t]*>|[\"“”«»]|(?<!\w)['‘][^'’\n]{2,}['’](?!\w)", re.MULTILINE)
_NOT_MEANT = re.compile(r"\b(said|says|saying|told|suggest(s|ed|ion)?|wrote|writes|recommend(s|ed)?|claim(s|ed)?|"
                        r"maybe|perhaps|might|what if|suppose|imagine|example|kidding|joking|"
                        r"never ?mind|scratch that|on second thought|actually,? no|wait,? no)\b")

_ASK = r"(ask(ing)?|wait(ing)?|confirm(ing|ation)?|permission|approval|check(ing)? (in )?with me)"
_ASKS = re.compile(r"\b" + _ASK + r"\b")
_LEAD = re.compile(
    r"^(?:(?:ok(?:ay)?|yes|yeah|yep|no(?! need)|nah|sure|please|also|and|so|just|hey|btw|by the way|again|"
    r"(?:in|for) (?:this|every|all|any) (?:project|repo)s?)[,:]?\s+)+")
_NOT = r"(?:don'?t|do not|never|stop|quit|no need|needn'?t)"
# "don't ask me", "stop asking", "you don't need to keep asking", "no need to confirm".
_RELEASE = re.compile(
    r"^(?:(?:you|agents)\s+)?" + _NOT + r"\s+(?:(?:to|need|have to|keep|even|ever|bother|always)\s+)*" + _ASK + r"\b")
_RELEASED = re.compile(r"\b" + _NOT + r"\s+(?:(?:to|need|have to|keep|even|ever|bother)\s+)*" + _ASK
                       + r"\b(\s+(me|for it|first|again))*")
# ... about what, and that it is not only about now.
_ABOUT = re.compile(r"\b(to|before|about|when|whenever|if|for)\s+(you\s+)?"
                    r"(?!(me|it|this|that|them|the|a|an|my|your|permission|approve|approval|confirm|"
                    r"confirmation|check|wait|every|each|you|i)\b)\w+")
_EACH_TIME = re.compile(r"\b(stop|quit|never|keep|again)\b")
# An instruction, not a remark: "you can merge", "always use", "merge ... without asking".
_TELLS = re.compile(
    r"^(?:(?:you|agents) (?:can|may|should)\s|i want you to\s|(?!(?:i|i'm|i've|it|it's|that|that's|this|these|"
    r"those|he|she|they|we|you|agents|why|what|when|how|who|if|did|does|do|is|are|was|were|the|a|an|my|your)\b))")
_LASTING = re.compile(r"\b(always|every ?time|each time|from now on|going forward|in (the )?future|by default)\b")
# Lasting only about work in general: "merge PRs once CI is green", "whenever a PR is green".
_GENERAL = re.compile(r"\b(automatically|as soon as|once|when|whenever|without\s+(\w+\s+){0,2}" + _ASK + r")\b")
_WORK = r"(prs?|pull requests?|reviews?|branch(es)?|releases?|issues?|deploys?|deployments?|commits?)"
_ANY_WORK = re.compile(r"\b(when(ever)?|if|once) (a|an|any|another) (\w+ )?" + _WORK + r"\b")
_PLURAL_WORK = re.compile(
    r"(?:^|\b(?:merge|approve|review|open|close|create|push|make|ship|cut|for|of|on|with|green|approved|reviewed|"
    r"when|whenever|once|your|docs?|small)\s+)"
    r"(?:prs|pull requests|reviews|branches|releases|issues|deploys|deployments|commits)\b(?!\s*#?\d)")
_LIMITED = re.compile(r"\b(don'?t|do not|never|not|no longer|stop|quit|can'?t|cannot|won'?t|shouldn'?t|mustn'?t|"
                      r"isn'?t|aren'?t|forbidden|prohibited|banned|hate|dislike|annoying|tired of)\b")
# One answer, one piece of work, or only for a while.
_ONCE = re.compile(
    r"\b((this|that|these|those|next)\b(?! (project|repo|repository|app|codebase|folder|is|are|pass\w*|has|have|"
    r"touch\w*|change|changes|need|needs|only|you|we|i|i've|fail|fails)\b)|just once|only once|"
    r"one time|for now|(?<!from )now|today|tonight|tomorrow|while|until|till|meantime)\b")
# Means something said before, which is not kept, unless the sentence names the work.
_POINTS_BACK = re.compile(r"\b(it|them)\b(?!'s)")
_NAMES_WORK = re.compile(r"\b" + _WORK + r"\b")
_ALL_PROJECTS = re.compile(r"\b(in|for|across|on) (every|all|any|each)( of)?( my| the)?( single)? "
                           r"(projects?|repos?|repositor(y|ies))\b")
_PROJECT = re.compile(r"\b(projects?|repos?|repositor(y|ies)|codebases?|apps?|here)\b")
_NARROWS = re.compile(r"\b(not|only|just|except|but|unless|other than|apart from|no|never)\b")

_WITHDRAWS = re.compile(
    _ASKS.pattern + r"|\b(approv\w*|allow\w*|check with|hold off|no longer|not any ?more|any ?more|take (it|that) back|"
    r"revoke\w*|changed my mind|from now on|going forward)\b")
_SMALL_WORDS = frozenset("""a about after again all also always an and any are as ask asking at be before but by can
    ci could do does done every for from future get give go going good green have here how i if in into is it its just keep
    like me more my need never new no not now of ok on once one only or our out please project projects so soon stop
    that the them then there these they this time to too until up use using want was we what when whenever while will
    with without work working would yes you your""".split())


def is_key(key: Any) -> bool:
    return isinstance(key, str) and key.startswith(KEY_PREFIX)


def key_for(text: str, scope: str) -> str:
    return KEY_PREFIX + hashlib.sha256(f"{scope}\n{text}".encode()).hexdigest()[:16]


# ── the records ────────────────────────────────────────────────────────────
def _record(key: Any, raw: Any) -> dict | None:
    """``raw`` as a clean record, or None when it is not one."""
    if not is_key(key) or not isinstance(raw, Mapping):
        return None
    scope, text = raw.get("scope"), raw.get("text")
    times = [raw.get("said_at") or 0, raw.get("ended_at") or 0]
    if (not isinstance(scope, str) or not _SCOPE.fullmatch(scope)
            or any(type(at) not in (int, float) or not math.isfinite(at) or at < 0 for at in times)):
        return None
    said, ended = map(float, times)
    if said <= ended:
        return {"scope": scope, "said_at": said, "ended_at": ended}
    if (not isinstance(text, str) or text != " ".join(text.split()) or not 0 < len(text) <= MAX_CHARS
            or key_for(text, scope) != key or said > time.time() + 86_400):
        return None
    return {"scope": scope, "text": text, "said_at": said, "ended_at": ended}


def join(held: Mapping[str, Any], more: Any) -> dict[str, dict]:
    """Two copies of the records as one: for each, the latest it was said and
    the latest it was ended. What is not a record is left out."""
    out = {key: dict(value) for key, value in held.items()}
    for key, raw in (more.items() if isinstance(more, Mapping) else ()):
        new = _record(key, raw)
        if new is None:
            continue
        old = out.get(key, new)
        both = {**old, **new, "said_at": max(old["said_at"], new["said_at"]),
                "ended_at": max(old["ended_at"], new["ended_at"])}
        joined = _record(key, both)
        if joined is not None:
            out[key] = joined
    return dict(sorted(out.items()))


def end(facts: Any, key: str, at: float | None = None) -> bool:
    """End the permission ``key``; whether it stood. ``at``: when the owner said
    so, which ends only what was said before. Without it, it ends now, also when
    the worker it was said on has a clock that runs ahead."""
    held = facts.grants().get(key)
    if held is None or "text" not in held:
        return False
    at = max(time.time(), held["said_at"]) if at is None else at
    return key in facts.merge_grants({key: {**held, "ended_at": at}})


def live(facts: Any, project: str | None) -> list[dict]:
    """The standing permissions that hold in ``project``, newest first, each
    with its ``id``. Read again as it was kept, so a stricter reading of a
    later version applies to old ones too."""
    from fluid.context.screening import screen_findings

    here = ("global", project or NOWHERE)
    held = [{"id": key, **g} for key, g in facts.grants().items()
            if g.get("text") and g.get("scope") in here and leave(g["text"]) and not screen_findings(g["text"])]
    return sorted(held, key=lambda g: (-g["said_at"], g["id"]))


def as_entry(grant: Mapping[str, Any]) -> dict:
    """A live permission in the shape of a fact the owner saved, to list it."""
    return {"id": grant["id"], "revision": 1, "text": grant["text"], "scope": grant["scope"], "protected": True,
            "provenance": "user", "when": WHEN, "created_at": grant["said_at"], "updated_at": grant["said_at"]}


def render_section(facts: Any, project: str | None) -> str | None:
    """The prompt section, or None when nothing was ever allowed here. What does
    not fit is left out whole: the agent then asks. Once one ended, the section
    says what is left, so an older copy in the chat does not stand."""
    lines, room = [], PROMPT_CHARS
    for grant in live(facts, project):
        said = time.strftime("%Y-%m-%d", time.gmtime(grant["said_at"]))
        line = f"- [{grant['id']}] {said}: \"{grant['text']}\""
        if len(line) < room:
            room -= len(line) + 1
            lines.append(line)
    if lines:
        return f"{HEADING}\n{INTRO}\n\n" + "\n".join(lines)
    if any(g.get("scope") in ("global", project or NOWHERE) for g in facts.grants().values()):
        return f"{HEADING}\n{NONE_LEFT}"
    return None


# ── reading a message ──────────────────────────────────────────────────────
def _plain(text: Any) -> str:
    return " ".join(str(text or "").replace("’", "'").lower().split())


def sentences(message: Any) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?;])\s+|\n+", str(message or "")) if s.strip()]


def leave(message: Any) -> list[str]:
    """The sentences of the owner's ``message`` that give lasting leave to act.
    None when anything in it may be somebody else's words or not meant as said.
    Errs towards none."""
    raw = str(message or "")
    if PART_MARK in raw or _QUOTED.search(raw) or _NOT_MEANT.search(_plain(raw)):
        return []
    parts = sentences(raw)
    given = [s for s in parts if _gives_leave(_plain(s))]
    # Another sentence that wants to be asked takes it back, or nearly.
    if any(_ASKS.search(_RELEASED.sub(" ", _plain(s))) for s in parts if s not in given):
        return []
    return given


def _gives_leave(sentence: str) -> bool:
    if sentence.endswith("?") or _ONCE.search(sentence):
        return False
    if _POINTS_BACK.search(sentence) and not _NAMES_WORK.search(sentence):
        return False
    sentence = _LEAD.sub("", sentence)
    lasting = bool(_LASTING.search(sentence))
    general = bool(_PLURAL_WORK.search(sentence) or _ANY_WORK.search(sentence))
    if _RELEASE.search(sentence):
        return lasting or general or bool(_EACH_TIME.search(sentence) and _ABOUT.search(sentence))
    rest = _RELEASED.sub(" ", sentence)
    return bool((lasting or (general and _GENERAL.search(sentence))) and _TELLS.search(sentence)
                and not _LIMITED.search(rest)
                and not _ASKS.search(re.sub(r"\bwithout\s+(\w+\s+){0,2}" + _ASK + r"\b", " ", rest)))


def scope_of(message: Any, project: str | None) -> str:
    """Where the permission in ``message`` holds: the project it was said in, or
    everywhere when the sentence that gives it says so and nothing narrows it."""
    everywhere = [s for s in map(_plain, leave(message)) if _ALL_PROJECTS.search(s)]
    wide = bool(everywhere) and all(
        not _NARROWS.search(_RELEASED.sub(" ", s)) and not _PROJECT.search(_ALL_PROJECTS.sub(" ", s)) for s in everywhere)
    others = [s for s in map(_plain, sentences(message)) if s not in everywhere]
    return "global" if wide and not any(_PROJECT.search(s) for s in others) else project or NOWHERE


def _content(text: str) -> set[str]:
    return {re.sub(r"(ing|es|ed|s|e)$", "", w) for w in re.findall(r"[a-z0-9]+", _plain(text))
            if w not in _SMALL_WORDS}


def worth_reading(text: Any, grants: Iterable[Mapping[str, Any]]) -> bool:
    """Whether the owner's ``text`` may give, or change, a standing permission:
    a missed change would leave agents acting against it, so this is generous
    while any stands."""
    if leave(text):
        return True
    held = list(grants)
    return bool(held) and bool(_WITHDRAWS.search(_plain(text))
                               or any(_content(str(text)) & _content(g["text"]) for g in held))


def message_with(quote: Any, entries: Iterable[dict]) -> dict | None:
    """The newest message the owner wrote that holds the words ``quote``: a few
    words of it, or all of a shorter one."""
    from fluid.codemode.reflection import owner_wrote

    words = str(quote or "").split()
    if not words:
        return None
    pattern = re.compile(r"(?<!\w)" + r"\s+".join(map(re.escape, words)) + r"(?!\w)", re.IGNORECASE)
    bare = re.compile(r"[\W_]+")
    found = [e for e in entries if e.get("kind") == "user" and owner_wrote(e)
             and (pattern.search(str(e.get("text") or "")) if len(" ".join(words)) >= 8 else
                  bare.sub(" ", _plain(e.get("text"))).strip() == bare.sub(" ", _plain(quote)).strip())]
    return max(found, key=lambda e: float(e.get("ts") or 0), default=None)


# ── the learner ────────────────────────────────────────────────────────────
def learner_lines(facts: Any, project: str | None) -> list[str]:
    """The permissions a reflection may end, for its prompt."""
    held = live(facts, project)
    return ["", "## Standing permissions (the owner's own messages)",
            *(f"[{g['id']}] {g['text']}" for g in held)] if held else []


def apply_output(facts: Any, text: str, entries: list[dict], project: str | None,
                 errors: list[str]) -> list[str]:
    """Keep and end the permissions a reflection points at; the change names.
    A store that cannot save raises, so the chat is read again."""
    from fluid.codemode.facts import MemoryStorageError

    changed: list[str] = []
    for tag in [dict(_ATTR.findall(m.group(1))) for m in _TAG.finditer(text or "")][:8]:
        try:
            said = message_with(tag.get("quote"), entries)
            if said is None:
                raise ValueError("not in a message the owner wrote")
            if "ends" in tag:
                done = _end(facts, tag["ends"], said, project)
                changed += [f"ended-permission:{tag['ends']}"] if done else []
            else:
                changed += [f"permission:{key}" for key in _keep(facts, said, project)]
        except MemoryStorageError:
            raise
        except ValueError as exc:
            errors.append(f"permission {str(tag.get('quote'))[:30]!r}: {exc}")
    return changed


def _keep(facts: Any, said: dict, project: str | None) -> list[str]:
    from fluid.context.screening import screen_findings

    raw = str(said.get("text") or "")
    body = " ".join(raw.split())
    if len(raw) > MAX_CHARS:  # as journaled: a longer one may be cut
        raise ValueError("the message is too long to keep whole")
    if not leave(raw) or not leave(body):
        raise ValueError("the message gives no clear lasting permission")
    if screen_findings(body):
        raise ValueError("the message matches an injection pattern")
    scope = scope_of(raw, said.get("project") or project)
    key = key_for(body, scope)
    return facts.merge_grants({key: {"scope": scope, "text": body, "said_at": float(said.get("ts") or 0), "ended_at": 0}})


def _end(facts: Any, key: str, said: dict, project: str | None) -> bool:
    if key not in {g["id"] for g in live(facts, project)}:
        raise ValueError(f"{key} is not a standing permission here")
    if facts.grants()[key].get("text") == " ".join(str(said.get("text") or "").split()):
        raise ValueError("the same message cannot end it")
    return end(facts, key, float(said.get("ts") or 0))

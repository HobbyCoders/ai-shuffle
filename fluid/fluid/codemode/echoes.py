"""What the owner says again in another chat.

One chat rarely shows that a request is a habit: "do it yourself, no
subagents" reads as a choice for one task, and a learner that sees one chat at
a time let it go in chat after chat. So each worker keeps the subject words of
what the owner wrote, and a line close to one from an earlier chat is a reason
to reflect on this chat and is pointed out to the learner.

Only words are kept, never a message: a chat's text goes to no other chat's
model. The list is local, bounded, and cleared by a Forget like the journal.
Matching is plain word overlap weighted by how rare a word is in the list; no
model is called.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import math
from pathlib import Path
import re
import time
from typing import Any

from fluid.codemode.triggers import stem

FILE = ".owner-words.json"
LOCK = ".owner-words"
KEEP_SECONDS = 90 * 86400
MAX_MESSAGES = 2_000
MESSAGE_CHARS = 600
#: How alike two messages are, 0 to 1, to count as said again. Most pairs past
#: it share a topic only: the learner decides, and a habit is rarely missed.
ALIKE = 0.33
MIN_SHARED = 2
MAX_SHOWN = 8

_STOP = frozenset("""
a about after all also am an and any are as at back be been but by can cant could did didnt do does doesnt dont for
from get go going good got had has have here how i if in into is isnt it its ive just know let lets like look make me
more my need no not now of off ok okay on one only or our out over please really see should so some still sure than
that thats the their them then there these they thing think this those to too up us very want was we were what when
where which why will with would yes you your youre
""".split())
_NOISE = re.compile(r"<[^>]+>|```.*?```|`[^`]*`|https?://\S+|@\S[^@\n]*?\.\w{2,5}\b|(?:[A-Za-z]:)?[\\/]\S+"
                    r"|^Answer to your question:", re.DOTALL)
_WORD = re.compile(r"[^\W\d_]\w{2,23}(?!\w)")


@dataclass(frozen=True)
class Echo:
    """A line of this chat, and how many earlier chats have one like it."""
    text: str
    shared: tuple[str, ...]
    chats: int


def words_of(text: Any) -> frozenset[str]:
    from fluid.context.screening import redact_secrets

    plain = _NOISE.sub(" ", str(redact_secrets(str(text or "")))[:MESSAGE_CHARS]).casefold()
    return frozenset(stem(w) for w in _WORD.findall(re.sub(r"['’]", "", plain)) if w not in _STOP)


def _rows(root: Path) -> list[dict]:
    from fluid.codemode.reflection import _read_json

    doc = _read_json(Path(root) / FILE)
    rows = doc.get("said") if isinstance(doc, dict) else None
    return [r for r in rows if isinstance(r, dict) and isinstance(r.get("words"), list)] if isinstance(rows, list) else []


def _owner_lines(entries: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    from fluid.codemode import standing
    from fluid.codemode.reflection import owner_wrote

    return [e for e in entries if e.get("kind") == "user" and owner_wrote(dict(e)) and not standing.flagged(e)]


def note(store: Any, session: str, entries: Iterable[Mapping[str, Any]]) -> None:
    """Keep the words of the owner's lines in ``entries``. What a Forget
    covers is left out, also one that lands while this waits for the lock."""
    from fluid.codemode.reflection import _float, _locked, _write_json

    new = [{"session": session, "at": _float(e.get("ts")), "words": sorted(words)}
           for e in _owner_lines(entries) if len(words := words_of(e.get("text"))) >= MIN_SHARED]
    if not new:
        return
    with _locked(Path(store.root), LOCK):
        floor = max(time.time() - KEEP_SECONDS, _float(store._facts.snapshot().get("forgotten_before")))
        rows = [r for r in [*_rows(store.root), *new] if _float(r.get("at")) > floor]
        _write_json(Path(store.root) / FILE, {"schema": 1, "said": rows[-MAX_MESSAGES:]})


def forget(root: Path, cutoff: float) -> int:
    """Drop what was said up to ``cutoff``; how many messages that was."""
    from fluid.codemode.reflection import _float, _locked, _write_json

    if not any(_float(r.get("at")) <= cutoff for r in _rows(root)):
        return 0
    with _locked(Path(root), LOCK):
        rows = _rows(root)
        kept = [r for r in rows if _float(r.get("at")) > cutoff]
        _write_json(Path(root) / FILE, {"schema": 1, "said": kept})
    return len(rows) - len(kept)


def find(store: Any, session: str, entries: Iterable[Mapping[str, Any]]) -> list[Echo]:
    """The owner's lines in ``entries`` that are like one he wrote in an
    earlier chat, most alike first."""
    from fluid.codemode.reflection import _float

    floor = _float(store._facts.snapshot(read_only=True).get("forgotten_before"))
    earlier = [(str(r.get("session")), frozenset(map(str, r["words"]))) for r in _rows(store.root)
               if r.get("session") != session and _float(r.get("at")) > floor]
    lines = [(str(e.get("text") or ""), words_of(e.get("text"))) for e in _owner_lines(entries)]
    if not earlier or not lines:
        return []
    seen = Counter(w for _, words in earlier for w in words)
    total = len(earlier) + 1

    def weight(words: Iterable[str]) -> float:
        return sum(math.log(1 + total / (1 + seen[w])) ** 2 for w in words)

    found = []
    for text, words in lines:
        alike = [(weight(shared) / math.sqrt(weight(words) * weight(other)), chat, shared)
                 for chat, other in earlier if len(shared := words & other) >= MIN_SHARED]
        alike = [a for a in alike if a[0] >= ALIKE]
        if alike:
            best = max(alike, key=lambda a: a[0])
            found.append((best[0], Echo(text, tuple(sorted(best[2])), len({chat for _, chat, _ in alike}))))
    return [echo for _, echo in sorted(found, key=lambda f: -f[0])][:MAX_SHOWN]


def worth_a_call(echoes: Iterable[Echo]) -> bool:
    """Whether one of these is a reason to reflect on its own: at the first
    repeat, then the second, fourth, eighth. A routine line that opens every
    chat ("review this PR") is not paid for each time."""
    return any(e.chats & (e.chats - 1) == 0 for e in echoes)


def lines_for(echoes: list[Echo]) -> list[str]:
    """The reflection prompt's section on them."""
    if not echoes:
        return []
    out = ["", "## The owner may have said this before",
           "Lines of his in this chat close to what he wrote in earlier chats, with the words they share. Many only "
           "share a topic: ignore those. Where the line asks for a way of working, it is a habit he has to keep "
           "repeating and not a one-task choice, however short it is: write the rule, quoting his line, unless a "
           "listed one already says it."]
    for e in echoes:
        said = " ".join(e.text.split())
        said = said if len(said) <= 300 else said[:299] + "…"
        out.append(f"- \"{said}\" (also in {e.chats} earlier chat{'' if e.chats == 1 else 's'}: {', '.join(e.shared[:12])})")
    return out

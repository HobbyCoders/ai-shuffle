"""SessionSearch against an exhaustive scorer, on opt-in disposable PostgreSQL.

The indexed search skips every piece it can prove irrelevant. Here a slow scorer
reads every message of a small history and tries every passage, straight from the
definition of the ranking; the two must name the same best chats, in the same
order, whenever the search does not call its answer partial. The scorer shares no
code with the search: the rules for words, letters, replies and passages are written again.

The random histories use pieces and passages of a dozen characters, and words that
lie inside each other, so that every edge turns up in most of them.
"""
# ruff: noqa: F811 - the imported fixtures are used by name
import os
import random
import re

import pytest
from psycopg2.extras import Json, execute_values

from tests.db.postgres_harness import pg_schema, requires_real_pg  # noqa: F401
from tests.db.test_session_recall_postgres import (  # noqa: F401
    PREFIX, _backfill_all, _best_run, _newest_since, _node, clean, recall)

pytestmark = requires_real_pg

HERE, THERE = os.path.abspath(os.sep + "rp-here"), os.path.abspath(os.sep + "rp-there")

TOOL_CALL = ("tool.use", {"tool_use_id": "t", "name": "Bash", "input": {"command": "cab log"}})
TOOL_RESULT = ("tool.result", {"tool_use_id": "t", "content_preview": "cab log"})
NEW_RUN = ("turn.started", {})
DISCARDED = ("system.note", {"subtype": "attempt_discarded"})
DROPPED = ("system.note", {"subtype": "provider_retry", "data": {"cause": "connection_dropped"}})
RETRY = ("system.note", {"subtype": "provider_retry", "data": {"cause": "overloaded"}})
THINKING = ("message.assistant", {"kind": "thinking", "content": "cab log catalog"})


def _said(text, **more):
    return "message.user", {"content": text, **more}


def _lower(text):
    """Lowercased one character for one: two capitals have no such letter."""
    return text.replace("\u0130", "\0").replace("\u212a", "\1").lower().replace("\0", "\u0130").replace("\1", "\u212a")


def _asked(query):
    """The words of a question, read like the texts."""
    return list(dict.fromkeys(map(_lower, query.split())))


def _choosing(terms, most, two_ways="σς"):
    """(the words that choose chats, whether the whole history is searched for them)."""
    rare = [t for t in terms if t not in ("a", "the", "why") and re.search(r"[^\W_]{3}", t)]
    # The index needs three letters in a row that the database can have stored in one way only.
    rare = [t for t in rare if re.search(r"[^\W_]{3}", re.sub(f"[{two_ways}]", " ", t))] or rare
    if rare:
        return sorted(rare, key=lambda t: (-len(t), t))[:most], True
    return terms[:most], False


def _messages(events):
    """The messages of a remote chat, each as its stored parts: [(text, time)]."""
    parts, streaming = [], False
    for _seq, kind, payload, ts in events:
        if kind == "message.user" and payload.get("not_sent"):
            continue  # the model never saw it
        text = payload.get("text") if kind == "assistant.text_delta" else (
            payload.get("content") if kind == "message.assistant" and payload.get("kind", "text") == "text" else None)
        if text:
            if parts and not (streaming and kind == "assistant.text_delta"):
                parts.append(("\n", ts))
            parts.append((text, ts))
            streaming = kind == "assistant.text_delta"
        elif kind == "tool.use":
            streaming = False
        elif kind in ("message.user", "turn.started", "tool.result") or (kind == "system.note" and (
                payload["subtype"] == "attempt_discarded" or payload["data"]["cause"] == "connection_dropped")):
            yield parts
            parts, streaming = [], False
            if kind == "message.user":
                yield [(payload["content"], ts)]
    yield parts


@pytest.fixture(autouse=True)
def only_these_chats(monkeypatch, recall):
    """Other suites leave chats in this database that hold everyday words."""
    from app.db import base

    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT DISTINCT session_id FROM session_recall_text WHERE session_id NOT LIKE %s "
                    "UNION SELECT session_id FROM fluid_session_nodes WHERE session_id NOT LIKE %s "
                    "UNION SELECT session_id FROM session_store_entries WHERE session_id NOT LIKE %s "
                    "UNION SELECT id FROM sessions WHERE id NOT LIKE %s", [PREFIX + "%"] * 4)
        others = {row["session_id"] for row in cur.fetchall()}
    monkeypatch.setattr(recall, "_private_recall_ids", lambda _viewer: set(others))


@pytest.fixture(autouse=True)
def nothing_but_the_proof(monkeypatch, recall):
    """After the proof a search reads more chats to list. In a small history that is
    all of them, which would hide every chat the proof had wrongly skipped."""
    monkeypatch.setattr(recall, "_SEARCH_SESSION_CAP", recall._SEARCH_PROVEN)
    monkeypatch.setattr(recall, "_SEARCH_ROWS_PER_SESSION", 0)


class History:
    """Chats as the product stores them, kept in memory for the exhaustive scorer."""

    def __init__(self, passage=1000):
        self.roots, self.native, self.stored, self.remote, self.passage = {}, [], [], {}, passage

    def chat(self, name, *texts, ts, root=None):
        """A native chat; its messages one second apart."""
        self.roots[PREFIX + name] = root
        self.native += [(PREFIX + name, f"n{i}", ts + i, text) for i, text in enumerate(texts)]

    def delegated(self, name, *texts, ts):
        self.stored += [(PREFIX + name, ts + i, text) for i, text in enumerate(texts)]

    def mirrored(self, name, *events, ts):
        """A chat another worker runs: (event type, payload) or a streamed text."""
        self.remote[PREFIX + name] = [
            (seq, *(("assistant.text_delta", {"text": e}) if isinstance(e, str) else e), ts + seq)
            for seq, e in enumerate(events, 1)]

    def store(self):
        from app.db import base

        with base.get_db() as conn:
            cur = conn.cursor()
            if self.roots:
                execute_values(cur, "INSERT INTO fluid_sessions(session_id,created_at,project_root) VALUES %s",
                               [(sid, 1.0, root) for sid, root in self.roots.items()])
            if self.native:
                execute_values(cur, "INSERT INTO fluid_session_nodes(session_id,node_id,ts,message) VALUES %s", [
                    (sid, key, ts, _node("user", [{"kind": "text", "text": text}])) for sid, key, ts, text in self.native])
            if self.stored:
                execute_values(cur, "INSERT INTO session_store_entries(project_key,session_id,entry,created_at) VALUES %s", [
                    ("p", sid, Json({"type": "user", "message": {"content": text}}), ts) for sid, ts, text in self.stored],
                    template="(%s,%s,%s,to_timestamp(%s))")
            if self.remote:
                execute_values(cur, "INSERT INTO sessions(id,title,owner_device_id) VALUES %s",
                               [(sid, "t", "test-remote") for sid in self.remote])
                execute_values(cur, "INSERT INTO session_events(id,session_id,seq,event_type,payload,created_at) VALUES %s", [
                    (f"{sid}-{seq}", sid, seq, kind, Json(payload), ts)
                    for sid, events in self.remote.items() for seq, kind, payload, ts in events],
                    template="(%s,%s,%s,%s,%s,to_timestamp(%s))")
        _backfill_all()

    def ranked(self, terms, choosing, everywhere, since=None):
        """Every chat with a match, by the definition of the ranking: chat -> (words, characters, time)."""
        recent = 0.0 if everywhere or since is None else since
        found = {}
        chats = [(sid, [[(text, ts)]]) for sid, ts, text in
                 [*((sid, ts, text) for sid, _key, ts, text in self.native), *self.stored] if ts >= recent]
        for sid, events in self.remote.items():
            # Without a word to look up, a chat is found by a recent event that holds one whole.
            if any(ts >= recent and word in _lower(str(payload.get("text") or payload.get("content") or ""))
                   for _seq, kind, payload, ts in events for word in choosing if payload.get("kind", "text") == "text"):
                chats.append((sid, _messages(events)))
        for sid, messages in chats:
            for parts in messages:
                starts = [sum(len(t) for t, _ in parts[:i]) for i in range(len(parts))]
                words, chars, start = _best_run(_lower("".join(t for t, _ in parts)), terms, choosing, starts[1:], self.passage)
                if words:
                    when = [ts for at, (_, ts) in zip(starts, parts) if at <= start][-1]
                    found[sid] = max(found.get(sid, (0,)), (words, -chars, when))
        return found


def _check(recall, history, query, project=None, since=None, top=10, find_terms=12):
    from app.db import base

    hits = recall._search_sync(query.split(), 1, None, project)
    assert not hits.partial
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT lower('É') = 'É' AS kept")
        kept = cur.fetchone()["kept"]
    choosing, everywhere = _choosing(_asked(query), find_terms, "éприветοδσς" if kept else "σς")
    found = history.ranked(_asked(query), choosing, everywhere, since)
    order = {sid: (bool(project) and history.roots.get(sid) is None, *(-x for x in key), sid)
             for sid, key in found.items() if not project or history.roots.get(sid) in (None, project)}
    want = [(sid, found[sid][0], -found[sid][1]) for sid in sorted(order, key=order.get)[:top]]
    assert [(h.session_id, h.best, h.spread) for h in hits[:top]] == want, query
    assert hits.newest_only == (since is not None and not everywhere)
    # The note about other projects may be too careful, but never leaves out a match that was read.
    if any(history.roots.get(sid) == THERE and key[2] >= (since or 0) for sid, key in found.items()):
        assert hits.elsewhere or not project
    return [h.session_id.removeprefix(PREFIX) for h in hits]


def test_words_that_only_score_can_lift_an_old_chat_to_the_top(recall, monkeypatch):
    history = History()
    for i in range(10):
        history.chat(f"new{i}", "deploy cache", ts=300.0 + i)
    history.chat("old", "cache v2 42", ts=1.0)
    history.store()
    _newest_since(monkeypatch, 200.0)
    assert _check(recall, history, "deploy cache v2 42")[0] == "old"


def test_words_past_the_lookup_cap_can_lift_an_old_chat_to_the_top(recall, monkeypatch):
    monkeypatch.setattr(recall, "_SEARCH_FIND_TERMS", 2)
    monkeypatch.setattr(recall, "_SEARCH_SCORING_TERMS", 1)
    history = History()
    for i in range(10):
        history.chat(f"new{i}", "longestword longerword", ts=300.0 + i)
    history.chat("old", "longerword quokka lemur", ts=1.0)
    history.store()
    _newest_since(monkeypatch, 200.0)
    assert _check(recall, history, "longestword longerword quokka lemur", find_terms=2)[0] == "old"


def test_a_passage_across_two_pieces_is_found(recall, monkeypatch):
    history = History()
    for i in range(10):
        history.chat(f"new{i}", "alpha" + " " * 700 + "beta", ts=300.0 + i)
    for i in range(30):  # so that looking up both words together is cheapest, and wrong
        history.chat(f"one{i}", "alpha", " " * 5, "beta", ts=250.0)
    monkeypatch.setattr(recall, "_SEARCH_SCAN_ROWS", 0)
    history.chat("old", " " * 890 + "alpha" + " " * 107 + "beta" + " " * 500, ts=1.0)
    history.store()
    _newest_since(monkeypatch, 200.0)
    assert _check(recall, history, "alpha beta")[0] == "old"


def test_chats_of_other_projects_do_not_set_the_bar(recall, monkeypatch):
    history = History()
    for i in range(12):
        history.chat(f"there{i}", "alpha beta", ts=300.0 + i, root=THERE)
    history.chat("here", "alpha", ts=1.0, root=HERE)
    history.chat("rootless", "alpha beta", ts=2.0)
    history.store()
    _newest_since(monkeypatch, 200.0)
    assert _check(recall, history, "alpha beta", HERE) == ["here", "rootless"]
    hits = recall._search_sync(["alpha", "beta"], 5, None, HERE)
    assert hits.elsewhere and hits.elsewhere_newest_only
    assert _check(recall, history, "alpha beta")[0] == "there11"


def test_words_the_model_never_saw_do_not_set_the_bar(recall, monkeypatch):
    history = History()
    for i in range(12):
        history.mirrored(f"stopped{i}", _said("alpha beta", not_sent=True), ts=300.0 + i)
    history.chat("old", "alpha", ts=1.0)
    history.store()
    _newest_since(monkeypatch, 200.0)
    assert _check(recall, history, "alpha beta") == ["old"]


def test_the_tightest_of_many_equal_matches_wins(recall):
    history = History()
    loose = "alpha" + " " * 800 + "beta"
    for i in range(60):
        history.chat(f"loose{i}", loose, ts=300.0 + i)
    history.chat("tight", "alpha beta", ts=100.0)
    history.chat("buried", "beta alpha", *[loose] * 30, ts=2.0)
    history.store()
    assert _check(recall, history, "alpha beta")[:2] == ["tight", "buried"]


def test_matches_far_apart_in_one_streamed_reply_are_one_passage(recall):
    history = History()
    deltas = ["alpha", *["abc "] * 88, "beta"]
    history.mirrored("reply", *deltas, ts=1.0)
    history.mirrored("cut", *deltas[:40], NEW_RUN, *deltas[40:], ts=500.0)
    history.mirrored("asked", *deltas[:40], _said("go on"), *deltas[40:], ts=900.0)
    history.mirrored("tool", *deltas[:40], TOOL_CALL, TOOL_RESULT, *deltas[40:], ts=1300.0)
    history.store()
    hits = recall._search_sync(["alpha", "beta"], 5, None)
    assert [(h.session_id.removeprefix(PREFIX), h.best) for h in hits] == [
        ("reply", 2), ("tool", 1), ("asked", 1), ("cut", 1)]
    _check(recall, history, "alpha beta")


def test_a_word_inside_a_longer_one_counts_at_the_edge_of_a_passage(recall, monkeypatch):
    history = History()
    for i in range(10):
        history.chat(f"new{i}", "api log", ts=300.0 + i)
    history.chat("old", "api log ".ljust(992) + "precachefailed", ts=1.0)
    history.store()
    _newest_since(monkeypatch, 200.0)
    assert _check(recall, history, "api log cache precachefailed")[0] == "old"


def test_a_word_is_counted_however_often_it_came_before(recall, monkeypatch):
    history = History()
    for i in range(10):
        history.chat(f"new{i}", "cache", ts=300.0 + i)
    history.chat("old", "cache " * 5000 + " " * 1000 + "cache deploy", ts=1.0)
    history.store()
    _newest_since(monkeypatch, 200.0)
    hits = recall._search_sync(["cache", "deploy"], 5, None)
    assert (hits[0].session_id, hits[0].best) == (PREFIX + "old", 2) and not hits.partial


@pytest.mark.parametrize("word, written", [
    ("résumé", "RÉSUMÉ"), ("école", "École"), ("привет", "ПРИВЕТ"), ("οδος", "ΟΔΟΣ")])
def test_a_capital_letter_the_database_left_alone_is_found(recall, monkeypatch, word, written):
    """``lower()`` changes only A to Z in the C locale, which is the one shipped."""
    history = History()
    for i in range(10):
        history.chat(f"new{i}", "cache", ts=300.0 + i)
    history.chat("old", f"cache {written}", ts=1.0)
    history.store()
    _newest_since(monkeypatch, 200.0)
    hits = recall._search_sync(["cache", word], 5, None)
    assert (hits[0].session_id, hits[0].best) == (PREFIX + "old", 2) and not hits.partial


# One character, or a letter and a mark; and the Kelvin sign, which looks like a K.
DOTTED, MARKED, KELVIN = "\u0130stanbul", "I\u0307stanbul", "300\u212a"


@pytest.mark.parametrize("query, found", [
    (DOTTED, "dotted"), (MARKED, "marked"), (MARKED.lower(), "marked"), (KELVIN, "kelvin"), ("300K", "plain"), ("300k", "plain")])
async def test_a_letter_is_found_as_it_is_spelled(recall, monkeypatch, query, found):
    """Each spelling finds itself and no other, like the two of an é."""
    from fluid.tools.builtins.session_search import handler
    from fluid.tools.registry import ToolCtx

    history = History()
    for i in range(10):
        history.chat(f"new{i}", "cache", ts=300.0 + i)
    for name, word in (("dotted", DOTTED), ("marked", MARKED), ("kelvin", KELVIN), ("plain", "300K")):
        history.chat(name, "cache " + "x " * 300 + f"cache {word} end", ts=1.0)
    history.store()
    _newest_since(monkeypatch, 200.0)
    ctx = ToolCtx(extra={"session_search": recall.PgFluidStore().search})
    outcome = await handler({"query": f"CACHE cache {query}", "scope": "all"}, ctx)
    lines = outcome.text.splitlines()
    assert lines[1].startswith(f"session {PREFIX}{found} "), outcome.text
    assert "score 2" in lines[1] and "score 2" not in "".join(lines[2:])  # a repeated word counts once
    alone = await handler({"query": query, "scope": "all"}, ctx)
    assert "1 session(s) matched" in alone.text and alone.text.endswith(" end"), alone.text


def test_unread_text_of_other_projects_is_not_called_a_match(recall):
    history = History()
    history.chat("there", "catalog/" + "x" * 100 + "/other", ts=2.0, root=THERE)
    history.chat("here", "nothing", ts=1.0, root=HERE)
    history.store()
    # Only the start of a long word is looked up, so this chat may match; it does not.
    long_word = "catalog/" + "x" * 100 + "/page"
    assert not recall._search_sync([long_word], 5, None)
    hits = recall._search_sync([long_word], 5, None, HERE)
    assert not hits and hits.elsewhere is True


def test_a_passage_the_database_stored_longer_is_found(recall, monkeypatch):
    """With ICU the dotted capital I takes two characters, so this one covers three pieces."""
    history = History()
    for i in range(10):
        history.chat(f"new{i}", "alpha" + " " * 950 + "beta", ts=300.0 + i)
    history.chat("old", " " * 880 + "alpha" + "\u0130" * 940 + "beta", ts=1.0)
    history.store()
    _newest_since(monkeypatch, 200.0)
    assert _check(recall, history, "alpha beta")[0] == "old"


def test_nothing_is_skipped_where_lowercasing_changes_lengths(recall):
    found = recall._FoundChats({"a": {"texts": [((1, -5, 1.0), "user", "cache", 1.0)]}}, 1, lambda _sid: 0, set)
    assert found.bar() is not None
    found.same_length = False
    assert found.bar() is None


def _with_an_extra_chat(recall, monkeypatch, over):
    """One long text that is only an extra: ten chats before it hold all three words."""
    from app.db import base, session_recall

    history = History()
    for i in range(10):
        history.chat(f"best{i}", *["cache deploy log"] * 10, ts=300.0 + 20 * i)
    history.chat("extra", "cache " * 5000 + "deploy", ts=1.0)
    history.store()
    with base.get_db() as conn:
        if not session_recall.stored_forms(conn.cursor(), [])[1]:
            pytest.skip("nothing is skipped in this locale, so no chat is an extra")
    monkeypatch.setattr(recall, "_SEARCH_SESSION_CAP", 25)
    monkeypatch.setattr(recall, "_SEARCH_ROWS_PER_SESSION", 8)
    best_passage = session_recall.best_passage

    def timed(text, terms, finding, joins, stop):
        return best_passage(text, terms, finding, joins, (lambda: over(stop)) if len(text) > 5000 else stop)

    monkeypatch.setattr(session_recall, "best_passage", timed)
    hits = recall._search_sync(["cache", "deploy", "log"], 5, None)
    assert not hits.partial and len(hits) >= 10
    return {h.session_id.removeprefix(PREFIX): h.best for h in hits}


def test_an_extra_chat_cut_off_by_the_time_limit_is_left_out(recall, monkeypatch):
    def out_of_time(stop):
        with monkeypatch.context() as mp:
            mp.setattr(recall.time, "monotonic", lambda: float("inf"))
            return stop()

    assert _with_an_extra_chat(recall, monkeypatch, out_of_time) == {f"best{i}": 3 for i in range(10)}


def test_an_extra_chat_is_added_in_time(recall, monkeypatch):
    assert _with_an_extra_chat(recall, monkeypatch, lambda stop: stop())["extra"] == 2


class _Locale:
    """A cursor whose ``lower()`` is that of another locale."""

    def __init__(self, cursor, collation):
        self.cursor, self.collation = cursor, collation

    def execute(self, sql, params=None):
        self.cursor.execute(re.sub(r"lower\((\w+)\)", f'lower(\\1 COLLATE "{self.collation}")', sql), params)

    def fetchall(self):
        return self.cursor.fetchall()


@pytest.mark.parametrize("collation", ["default", "C", "C.utf8", "und-x-icu", "tr-x-icu", "lt-x-icu"])
def test_sql_finds_whatever_python_counts_in_any_locale(collation):
    """The skip rule rests on this: every character of Unicode, then random texts
    of those that change their length or depend on the letters around them."""
    from app.db import base, session_recall

    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM pg_collation WHERE collname = %s", (collation,))
        if cur.fetchone() is None:
            pytest.skip(f"this PostgreSQL has no {collation}")
        cur = _Locale(cur, collation)
        # Characters that Python or the database changes; no other can disagree.
        read = {chr(i): session_recall.searchable(chr(i)) for i in range(1, 0x110000) if not 0xD800 <= i < 0xE000}
        assert all(len(char) == 1 for char in read.values())
        cur.execute("SELECT c, lower(c) AS stored FROM (SELECT chr(i) AS c FROM generate_series(1, 1114111) i "
                    "WHERE i NOT BETWEEN 55296 AND 57343 OFFSET 0) u WHERE lower(c) <> c")
        stored = {row["c"]: row["stored"] for row in cur.fetchall()}
        cased = [char for char, lower in read.items() if lower != char or char in stored]
        forms, same_length = session_recall.stored_forms(cur, [read[char] for char in cased])
        assert len(cased) > 1000 and not [c for c in cased if stored.get(c, c) not in forms[read[c]]]

        assert collation == "default" or same_length == ("-x-icu" not in collation)

        # Words of plain letters, and of letters without capitals, keep the plain lookup.
        for word in ("kiosk-log_1", "東京サーバー") if collation not in ("default", "tr-x-icu") else ():
            assert session_recall.term_test(word, *session_recall.stored_forms(cur, [word]))[::2] == ("{0} LIKE %s", True)

        rng = random.Random(3)
        letters = "iIjJ\u0130\u0131\u012eÌìσςΣΑ\u212akKéÉßẞ東.%_\\|ab \u0300\u0307"
        known = session_recall.stored_forms(cur, [session_recall.searchable(letters)])
        texts, tests = [], []
        for _ in range(1_500):
            text = "".join(rng.choices(letters, k=rng.randint(1, 12)))
            read, at = session_recall.searchable(text), rng.randrange(len(text))
            texts.append(text)
            tests.append(session_recall.term_test(read[at:at + rng.randint(1, 6)], *known))
        for test in {test for test, _pattern, _indexed in tests}:
            some = [(text, pattern) for text, (kind, pattern, _indexed) in zip(texts, tests) if kind == test]
            cur.execute("SELECT c, p FROM (SELECT x.c AS raw, x.p, lower(c) AS c FROM unnest(%s::text[], %s::text[]) x(c, p) OFFSET 0) t "
                        f"WHERE NOT {test.replace('%s', 'p').format('c')}", tuple(map(list, zip(*some))))
            assert not cur.fetchall(), test


# (characters of a piece and of a passage, how far pieces overlap); the last is the real one.
SIZES = [(12, 4), (20, 4), (28, 8), (1000, 100)]
# "catal" is all that the index can look up of the longer ones when pieces overlap by 4.
LOOKED_UP = ["cab", "log", "catalog", "catalogcablog", "abab"]
# Letters with a capital outside ASCII; the last three have no three plain letters in a row.
CASED = ["résumé", "log\u0130", "logi\u0307", "cab\u212a", "abé", "привет", "οδος"]
SCORING = ["a", "ab", "the", "42"]


@pytest.fixture
def cut(monkeypatch):
    """``cut(chars, overlap)`` makes pieces and passages that small."""
    from app.db import base, session_recall

    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT pg_get_functiondef('recall_pieces(text)'::regprocedure) AS sql")
        real = cur.fetchone()["sql"]

    def cut(chars, overlap):
        sizes = {"1000": chars, "225": (chars - overlap) // 4, "100": overlap}
        assert sizes.keys() <= set(re.findall(r"\d+", real))
        with base.get_db() as conn:
            conn.cursor().execute(re.sub(r"\d+", lambda n: str(sizes.get(n[0], n[0])), real))
        for name, value in (("CHUNK_CHARS", chars), ("PASSAGE_CHARS", chars), ("CHUNK_OVERLAP", overlap)):
            monkeypatch.setattr(session_recall, name, value)

    yield cut
    with base.get_db() as conn:
        conn.cursor().execute(real)


def _text(rng, chars, overlap, most):
    """Words with and without a gap, some again and again, and gaps around the
    sizes where pieces and passages end."""
    gaps = (0, 0, 0, 1, 1, 2, overlap - 1, overlap, overlap + 1, chars - overlap, chars - 9, chars - 3, chars)
    parts = [" " * rng.choice(gaps)]
    for _ in range(rng.randint(1, most)):
        word = rng.choice(rng.choice((LOOKED_UP, SCORING, CASED, ["catalyst", "logi", "cabk", "c", "b", "\u212a"])))
        word = rng.choice((word, word, word.upper(), word.capitalize()))
        parts.append((word + " " * rng.choice((0, 0, 1))) * rng.choice((1, 1, 1, 1, 2, 9)))
        parts.append(" " * rng.choice(gaps))
    return "".join(parts)


def _remote_events(rng, text, chars):
    events = []
    for _ in range(rng.randint(1, 8)):
        said, size = text(), rng.choice((1, 2, 3, 5, 9, 5000) if chars < 100 else (7, 90, 5000))
        reply = [said[at:at + size] for at in range(0, len(said), size)]
        for _ in range(rng.choice((0, 1, 1, 3))):  # in the middle of a reply, even of a word
            reply.insert(rng.randint(0, len(reply)), rng.choice((
                TOOL_CALL, TOOL_RESULT, TOOL_RESULT, NEW_RUN, DISCARDED, DROPPED, RETRY, THINKING, "",
                _said(text(), not_sent=True), ("message.assistant", {"kind": "text", "content": text()}))))
        events += reply
        events += rng.choice(([], [TOOL_CALL], [TOOL_CALL, TOOL_RESULT], [TOOL_CALL, TOOL_RESULT], [NEW_RUN], [_said(text())]))
    return events


def _random_history(rng, chars, overlap):
    # With a word or two in each message, only what lies next to it can add another.
    most = rng.choice((1, 1, 2, 8))

    def text():
        return _text(rng, chars, overlap, most)

    history = History(chars)
    # Sometimes mostly chats of one kind, or the others would always win.
    for i in range(rng.choice((0, 2, 8, 24))):
        history.chat(f"n{i}", *[text() for _ in range(rng.randint(1, 3))], ts=float(rng.randint(1, 400)),
                     root=rng.choice((None, HERE, HERE, THERE)))
    for i in range(rng.choice((0, 0, 3, 12))):
        history.delegated(f"d{i}", *[text() for _ in range(rng.randint(1, 2))], ts=float(rng.randint(1, 400)))
    for i in range(rng.choice((4, 20, 20))):
        history.mirrored(f"r{i}", *_remote_events(rng, text, chars), ts=float(rng.randint(1, 400)))
    return history


@pytest.mark.parametrize("seed", range(32))
def test_the_best_chats_are_those_of_an_exhaustive_search(recall, monkeypatch, cut, seed):
    from app.db import session_recall

    rng = random.Random(seed)
    size = SIZES[seed % len(SIZES)]
    cut(*size)
    history = _random_history(rng, *size)
    history.store()
    monkeypatch.setattr(session_recall, "_PASSAGE_STEPS", 3)
    for _ in range(12):
        # Small batches and few chats to prove: every step is a chance to stop too early.
        for name, values in (("_SEARCH_LOOKUP_ROWS", (1, 20_000)), ("_SEARCH_SCORE_ROWS", (1, 7, 100)),
                             ("_SEARCH_SCAN_ROWS", (0, 1_500)), ("_SEARCH_JOIN_CHATS", (1, 200)),
                             ("_SEARCH_SCORING_TERMS", (0, 1, 12)), ("_SEARCH_FIND_TERMS", (1, 2, 12, 12)),
                             ("_SEARCH_PROVEN", (1, 3, 10))):
            monkeypatch.setattr(recall, name, rng.choice(values))
        monkeypatch.setattr(recall, "_SEARCH_SESSION_CAP", recall._SEARCH_PROVEN)
        # Words that only score make it skip less, so half of the queries have none.
        only_score = rng.sample(SCORING, rng.choice((0, 0, 0, 1, 2, 3)))
        query = rng.sample(LOOKED_UP, rng.choice((0, 1, 2, 3, 4) if only_score else (1, 2, 3, 4))) + only_score
        query += rng.sample(CASED, rng.choice((0, 0, 1, 2)))
        query = [rng.choice((word, word.upper())) for word in query]
        rng.shuffle(query)
        since = rng.choice((None, 100.0, 300.0, 390.0))
        _newest_since(monkeypatch, since)
        _check(recall, history, " ".join(query), rng.choice((None, HERE)), since,
               recall._SEARCH_PROVEN, recall._SEARCH_FIND_TERMS)

"""SessionSearch against an exhaustive scorer, on opt-in disposable PostgreSQL.

The indexed search skips every piece it can prove irrelevant. Here a slow scorer
reads every message of a small history and tries every passage, straight from the
definition of the ranking; the two must name the same best ten chats, in the same
order, whenever the search does not call its answer partial.
"""
# ruff: noqa: F811 - the imported fixtures are used by name
import os
import random

import pytest
from psycopg2.extras import Json, execute_values

from tests.db.postgres_harness import pg_schema, requires_real_pg  # noqa: F401
from tests.db.test_session_recall_postgres import (  # noqa: F401
    PREFIX, _backfill_all, _best_run, _newest_since, _node, clean, recall)

pytestmark = requires_real_pg

HERE, THERE = os.path.abspath(os.sep + "rp-here"), os.path.abspath(os.sep + "rp-there")
TOP = 10


class History:
    """Chats as the product stores them, kept in memory for the exhaustive scorer."""

    def __init__(self):
        self.roots, self.native, self.stored, self.remote = {}, [], [], {}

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

    def messages(self):
        """(chat, text, where stored rows join in it, time of the character) of every message."""
        for sid, _key, ts, text in self.native:
            yield sid, text, [], lambda _at, ts=ts: ts
        for sid, ts, text in self.stored:
            yield sid, text, [], lambda _at, ts=ts: ts
        for sid, events in self.remote.items():
            reply = []
            for _seq, kind, payload, ts in [*events, (0, "turn.started", {}, 0.0)]:
                if kind == "assistant.text_delta":
                    reply.append((payload["text"], ts))
                    continue
                if payload.get("not_sent"):
                    continue
                if reply:
                    starts = [sum(len(t) for t, _ in reply[:i]) for i in range(len(reply))]
                    yield (sid, "".join(t for t, _ in reply), starts[1:],
                           lambda at, starts=starts, reply=reply: max(ts for s, (_, ts) in zip(starts, reply) if s <= at))
                reply = []
                if kind == "message.user":
                    yield sid, payload["content"], [], lambda _at, ts=ts: ts

    def best(self, recall, query, project=None):
        """The ranking by its definition: (chat, words, characters) of the best ten."""
        terms = list(dict.fromkeys(query.split()))
        finding = recall._finding_terms(terms)
        ranked = {}
        for sid, text, joins, when in self.messages():
            root = self.roots.get(sid)
            if project and root not in (None, project):
                continue
            words, chars, start = _best_run(text, terms, finding, joins)
            if words:
                key = (bool(project) and root is None, -words, chars, -when(start), sid)
                ranked[sid] = min(ranked.get(sid, key), key)
        return [(key[-1], -key[1], key[2]) for key in sorted(ranked.values())[:TOP]]


def _check(recall, history, query, project=None):
    hits = recall._search_sync(query.split(), 5, None, project)
    assert not hits.partial
    want = history.best(recall, query, project)
    assert [(h.session_id, h.best, h.spread) for h in hits[:TOP]] == want, query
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
    assert _check(recall, history, "longestword longerword quokka lemur")[0] == "old"


def test_a_passage_across_two_pieces_is_found(recall, monkeypatch):
    history = History()
    for i in range(10):
        history.chat(f"new{i}", "alpha" + " " * 700 + "beta", ts=300.0 + i)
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
    assert hits.elsewhere == 12 and hits.elsewhere_newest_only
    assert _check(recall, history, "alpha beta")[0] == "there11"


def test_words_the_model_never_saw_do_not_set_the_bar(recall, monkeypatch):
    history = History()
    for i in range(12):
        history.mirrored(f"stopped{i}", ("message.user", {"content": "alpha beta", "not_sent": True}), ts=300.0 + i)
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
    history.mirrored("cut", *deltas[:40], ("turn.started", {}), *deltas[40:], ts=500.0)
    history.mirrored("asked", *deltas[:40], ("message.user", {"content": "go on"}), *deltas[40:], ts=900.0)
    history.store()
    hits = recall._search_sync(["alpha", "beta"], 5, None)
    assert [(h.session_id.removeprefix(PREFIX), h.best) for h in hits] == [("reply", 2), ("asked", 1), ("cut", 1)]
    _check(recall, history, "alpha beta")


WORDS = ["deploy", "cache", "socket", "lemur", "quokka", "deployed"]
SCORING = ["the", "v2", "42", "why"]


def _text(rng):
    """Words and runs of filler around the sizes where pieces and passages end."""
    parts = []
    for _ in range(rng.choice((1, 2, 3, 5))):
        parts.append(rng.choice(WORDS if rng.random() < 0.6 else SCORING))
        parts.append(" " * rng.choice((1, 1, 2, 30, 95, 101, 400, 780, 890, 990, 1100)))
    return " " * rng.choice((0, 0, 1, 850, 899)) + "".join(parts)


def _random_history(rng):
    history = History()
    for i in range(rng.randint(12, 30)):
        history.chat(f"n{i}", *[_text(rng) for _ in range(rng.randint(1, 3))], ts=float(rng.randint(1, 400)),
                     root=rng.choice((None, HERE, HERE, THERE)))
    for i in range(rng.randint(0, 6)):
        history.delegated(f"d{i}", *[_text(rng) for _ in range(rng.randint(1, 2))], ts=float(rng.randint(1, 400)))
    for i in range(rng.randint(0, 6)):
        events = []
        for _ in range(rng.randint(1, 3)):
            text, size = _text(rng), rng.choice((3, 7, 40, 5000))
            events += [text[at:at + size] for at in range(0, len(text), size)]
            events += rng.choice(([], [("turn.started", {})], [("message.user", {"content": _text(rng)})],
                                  [("message.user", {"content": _text(rng), "not_sent": True})]))
        history.mirrored(f"r{i}", *events, ts=float(rng.randint(1, 400)))
    return history


@pytest.mark.parametrize("seed", range(12))
def test_the_best_ten_are_those_of_an_exhaustive_search(recall, monkeypatch, seed):
    rng = random.Random(seed)
    history = _random_history(rng)
    history.store()
    # Small batches: every lookup and every scoring round is a chance to stop too early.
    monkeypatch.setattr(recall, "_SEARCH_LOOKUP_ROWS", rng.choice((1, 20_000)))
    monkeypatch.setattr(recall, "_SEARCH_SCORE_ROWS", rng.choice((1, 7, 100)))
    monkeypatch.setattr(recall, "_SEARCH_SCAN_ROWS", rng.choice((0, 1_500)))
    for _ in range(12):
        query = rng.sample(WORDS, rng.randint(1, 4)) + rng.sample(SCORING, rng.randint(0, 3))
        _newest_since(monkeypatch, rng.choice((None, 100.0, 300.0, 390.0)))
        _check(recall, history, " ".join(query), rng.choice((None, HERE)))

"""The owner's chat search against the full scan it replaced, on disposable PostgreSQL.

``search_sessions_paginated`` finds candidates in the search table and tests them
chat by chat until the page is full. ``chat_search_before`` is a frozen copy of the
search as it was, which reads every transcript. Both must return the same page for
any query, and the total must be the real one as soon as nothing follows.

The random histories cut messages into pieces of some fifty characters and take most
queries out of the texts themselves, so that matches cross the borders of pieces,
of text blocks and of the harness notes that search does not show.
"""
# ruff: noqa: F811 - the imported fixtures are used by name
import random
from datetime import datetime, timedelta, timezone

import pytest
from psycopg2.extras import Json, execute_values

from app.core.harness_reminders import HARNESS_REMINDER_OPENERS, search_visible_text
from tests.db import chat_search_before
from tests.db.postgres_harness import pg_schema, requires_real_pg  # noqa: F401
from tests.db.test_session_recall_postgres import PREFIX, _backfill_all, clean  # noqa: F401
from tests.db.test_session_search_oracle_postgres import cut  # noqa: F401

pytestmark = requires_real_pg

START = datetime(2026, 1, 1, tzinfo=timezone.utc)
WORDS = ["deploy", "deploys", "cache", "ca", "a", "the", "of", "v2", "résumé", "RÉSUMÉ", "привет", "東京", "İx", "ß",
         "50%", "donaudampfschifffahrt", "100%_done", "snake_case", "back\\slash", "it's", "\"quoted\"", "e-mail", "foo.py", "()", "running", "\t"]
GAPS = [" "] * 12 + ["  ", "\n", "\n", "\n\n", " \n", "", "", "\u00a0", " " * 25, " " * 47]


def _text(rng, most=9):
    text = "".join(rng.choice(WORDS) + rng.choice(GAPS) for _ in range(rng.randint(1, most)))
    return text.strip() if rng.random() < 0.7 else text


def _note(rng):
    opener = rng.choice([*HARNESS_REMINDER_OPENERS[:4], "Something a person typed"])
    return f"<system-reminder>\n{opener}{_text(rng)}\n</system-reminder>"


def _user_text(rng):
    """Typed text with notes in front of it, in it, behind it, or in an open code fence."""
    parts = [_text(rng)]
    for _ in range(rng.choice((0, 0, 1, 1, 2))):
        parts += [_note(rng), rng.choice(("", _text(rng, 3)))]
    if rng.random() < 0.15:
        parts.insert(0, "```")
    if rng.random() < 0.15:
        parts.pop(0)
    return rng.choice(("\n", "\n", "\n\n")).join(parts)


def _blocks(rng, role):
    make = _user_text if role == "user" else _text
    return [rng.choice((make(rng), make(rng), make(rng), "", _note(rng))) for _ in range(rng.choice((1, 1, 2, 3)))]


class History:
    """Random chats, and what a person can see of them."""

    def __init__(self, rng):
        self.rng, self.seen = rng, []
        self.sessions, self.messages, self.entries, self.nodes = [], [], [], []
        for i in range(rng.choice((8, 12, 30))):
            self.chat(f"{PREFIX}chat{i:02}")

    def chat(self, sid):
        rng = self.rng
        # Few different times: many chats and messages share one.
        self.sessions.append((
            sid, rng.choice((None, "Untitled", "Untitled", _text(rng, 3))),
            rng.choice((sid + "-sdk", sid + "-sdk", PREFIX + "shared-sdk", None)),
            START + timedelta(days=rng.randint(0, 6)) if rng.random() < 0.95 else None,
            rng.choice(("active", "active", "active", "active", None, "failed")),
            rng.random() < 0.1 or None, rng.random() < 0.1 or None,
            rng.choice((None, None, PREFIX + "user")), rng.choice((None, None, "this-install", "other-install")),
            rng.choice((None, PREFIX + "one", PREFIX + "two")), rng.choice((None, PREFIX + "one", PREFIX + "two"))))
        sdk = self.sessions[-1][2] or sid + "-orphan"
        kinds = rng.choice(("m", "s", "n", "n", "mn", "msn"))
        for i in range(rng.randint(1, 5)):
            for kind in kinds:
                at = START + timedelta(hours=rng.randint(0, 50))
                {"m": self.message, "s": self.entry, "n": self.node}[kind](sid if kind == "m" else sdk, i, at)

    def message(self, sid, _i, at):
        text = _text(self.rng)
        self.seen.append(text)
        self.messages.append((sid, self.rng.choice(("user", "assistant", "assistant", "system", "tool_use")), text, at))

    def entry(self, sdk, _i, at):
        rng = self.rng
        role = rng.choice(("user", "user", "assistant", "assistant", "summary"))
        texts = _blocks(rng, role)
        self.seen.append(" ".join(map(search_visible_text, texts)))
        content = texts[0] if len(texts) == 1 and rng.random() < 0.5 else [
            {"type": "text", "text": t} for t in texts] + [{"type": "tool_use", "input": {"x": _text(rng)}}]
        entry = {"type": role, "message": {"content": content}}
        if rng.random() < 0.15:
            entry[rng.choice(("isMeta", "isSidechain"))] = rng.choice((True, False, "true"))
        self.entries.append(("p", sdk, rng.choice((None,) * 9 + ("agent.jsonl",)), Json(entry), at))

    def node(self, sdk, i, at):
        rng = self.rng
        role = rng.choice(("user", "user", "assistant", "assistant", "system"))
        texts = _blocks(rng, role)
        self.seen.append(" ".join(map(search_visible_text, texts)))
        message = {"role": role, "content": [{"kind": "text", "text": t} for t in texts]}
        if role == "user" and rng.random() < 0.3:
            # The end of the typed prompt in all blocks together: search joins these with nothing between.
            joined = "".join(texts)
            end = rng.choice((rng.randint(0, len(texts[0])), rng.randint(0, len(joined)), len(joined)))
            message["submitted_prompt"] = rng.choice((end, end, end, _text(rng), 9_999))
            self.seen.append(joined[:end])
        if rng.random() < 0.3:
            message["content"].insert(rng.randint(0, 1), {
                "kind": "toolresultblock", "content": [{"kind": "text", "text": _text(rng)}]})
        self.nodes.append((sdk, f"n{len(self.nodes)}-{i}", at.timestamp(), Json(message)))

    def store(self):
        from app.db import base

        with base.get_db() as conn:
            cur = conn.cursor()
            cur.execute("INSERT INTO api_users(id, name, api_key_hash) VALUES (%s, 'u', %s)", (PREFIX + "user",) * 2)
            for name in (PREFIX + "one", PREFIX + "two"):
                cur.execute("INSERT INTO projects(id, name, path) VALUES (%s, 'p', %s) ON CONFLICT DO NOTHING", (name,) * 2)
                cur.execute("INSERT INTO agents(id, name, config) VALUES (%s, 'a', '{}') ON CONFLICT DO NOTHING", (name,))
            sessions = [(*row, None, None)[:11] for row in self.sessions]
            for table, columns, rows in (
                ("sessions", "id, title, sdk_session_id, updated_at, status, hidden, is_worker, api_user_id, instance_id, "
                             "project_id, profile_id", sessions),
                ("session_messages", "session_id, role, content, created_at", self.messages),
                ("session_store_entries", "project_key, session_id, subpath, entry, created_at", self.entries),
                ("fluid_session_nodes", "session_id, node_id, ts, message", self.nodes),
            ):
                if rows:
                    execute_values(cur, f"INSERT INTO {table}({columns}) VALUES %s", rows)
        _backfill_all()

    def query(self):
        """Mostly a piece of a text, as someone remembers it; sometimes words from anywhere."""
        rng = self.rng
        text = rng.choice(self.seen)
        if not text.strip() or rng.random() < 0.3:
            text = rng.choice((" ", " ", "  ", "_", "%")).join(rng.sample(WORDS, rng.choice((1, 1, 2, 3))))
        elif rng.random() < 0.5:  # over a border, where blocks or notes may have been
            at = rng.choice([i for i, char in enumerate(text) if char.isspace()] or [0])
            text = text[max(0, at - rng.randint(1, 12)):at + rng.randint(2, 12)]
        else:
            start = rng.randrange(len(text))
            text = text[start:start + rng.choice((1, 2, 3, 6, 10, 20, 40, 90))]
        return rng.choice((text, text, text.upper(), text.lower(), text + rng.choice(WORDS)))


def _before(query, **filters):
    """All chats the old search finds, in its order."""
    rows, total = chat_search_before.search_sessions_paginated(query, limit=1_000, **filters)
    assert len(rows) == total
    return rows


def _expected(query, **filters):
    """What the old search finds, and one kind of match that it misses.

    It wants more of a long first word in one piece than the new search looks up.
    That tells them apart only where a prompt is joined from blocks within the word.
    """
    from app.db import base, session_recall, sessions

    before = _before(query, **filters)
    if len((query.split() or [""])[0]) <= sessions._SEARCH_HEAD_CHARS:
        return before
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(session_recall, "CHUNK_OVERLAP", sessions._SEARCH_HEAD_CHARS - 1)
        expected = _before(query, **filters)
    known = {row["id"] for row in before}
    more = [row["id"] for row in expected if row["id"] not in known]
    assert [row["id"] for row in expected if row["id"] in known] == [row["id"] for row in before]
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("""SELECT s.id FROM sessions s JOIN fluid_session_nodes n ON n.session_id = s.sdk_session_id
            WHERE s.id = ANY(%s) AND jsonb_typeof(n.message->'submitted_prompt') = 'number'
            AND (n.message->>'submitted_prompt')::int > length(jsonb_path_query_first(
                n.message, '$.content[*] ? (@.kind == "text")')->>'text')""", (more,))
        assert {row["id"] for row in cur.fetchall()} == set(more), query
    return expected


def _check(query, limit, offset, exact_quotes=(), before=None, **filters):
    from app.db import sessions

    before = _expected(query, **filters) if before is None else before
    want = before[offset:offset + limit]
    rows, total = sessions.search_sessions_paginated(query, limit=limit, offset=offset, **filters)
    said = (query, limit, offset, filters)
    assert [(r["id"], r["match_type"]) for r in rows] == [(r["id"], r["match_type"]) for r in want], said
    # The real total, or one more than this page when others follow.
    assert total == min(len(before), offset + limit + 1), said
    for row, old in zip(rows, want):
        # A chat with matches at one time, or of two sources, had no defined quote.
        if row["match_type"] == "title" or row["id"] in exact_quotes:
            assert (row["match_snippet"], row["match_time"]) == (old["match_snippet"], old["match_time"]), said
    return len(before[offset:offset + limit + 1])


@pytest.fixture(autouse=True, params=["before the search indexes", "with the search indexes"])
def search_indexes(clean, request):
    """The table's last own index, and the two of ``search_index``, which search does without until they are built."""
    from app.db import base, recall_index_retirement, search_index

    def drop():
        with base.get_db() as conn:
            conn.cursor().execute(f"DROP INDEX IF EXISTS {', '.join(search_index._INDEXES)}")

    drop()
    _backfill_all()
    assert recall_index_retirement.run_pass(seconds=10)
    if request.param.startswith("with "):
        assert search_index.run_pass() and search_index.ready()
    yield
    drop()


@pytest.fixture
def small(cut, monkeypatch):
    """Pieces of 48 characters that overlap by 20, and as much less of a query to look up."""
    from app.db import sessions

    cut(48, 20)
    monkeypatch.setattr(sessions, "_SEARCH_HEAD_CHARS", 15)


def _disturb(rng, cur):
    """States in which the search table holds less than the text of a message."""
    from app.db import session_recall

    cur.execute("SELECT source, session_id, row_key FROM session_recall_text WHERE part = 0 AND source <> 'e' "
                "AND session_id LIKE %s ORDER BY 1, 2, 3", (PREFIX + "%",))
    for row in cur.fetchall():
        key = (row["source"], row["session_id"], row["row_key"])
        chance = rng.random()
        if chance < 0.2:  # too long for the writer: only a marker so far
            cur.execute("UPDATE session_recall_text SET part = %s, body = '' WHERE (source, session_id, row_key, part) "
                        "= (%s, %s, %s, 0)", (session_recall.PENDING, *key))
            cur.execute("DELETE FROM session_recall_text WHERE (source, session_id, row_key) = (%s, %s, %s) AND part > 0", key)
        elif chance < 0.4 and key[0] == "n":  # too long for the index: cut off at its last piece
            cur.execute("UPDATE session_recall_text SET part = %s, body = 'x' WHERE (source, session_id, row_key, part) "
                        "= (%s, %s, %s, 0)", (session_recall.NATIVE_CAPPED_PART, *key))
            cur.execute("DELETE FROM session_recall_text WHERE (source, session_id, row_key) = (%s, %s, %s) "
                        "AND part <> %s", (*key, session_recall.NATIVE_CAPPED_PART))


@pytest.mark.parametrize("seed", range(24))
def test_every_page_is_the_page_of_the_full_scan(small, monkeypatch, seed):
    from app.db import base, sessions

    rng = random.Random(seed)
    history = History(rng)
    history.store()
    if seed % 2:
        with base.get_db() as conn:
            _disturb(rng, conn.cursor())
    monkeypatch.setattr("app.core.config.settings.instance_id", "this-install", raising=False)
    monkeypatch.setattr(sessions, "_share_sessions_across_installs", lambda: seed % 3 > 0)
    monkeypatch.setattr(sessions, "_search_page_unindexed",
                        lambda *args: pytest.fail("the search table was not used"))
    quotable = _one_quote(history)
    found = 0
    for _ in range(60):
        monkeypatch.setattr(sessions, "_SEARCH_LIST_ROWS", rng.choice((1, 3, 10, 20_000, 20_000, 20_000)))
        monkeypatch.setattr(sessions, "_SEARCH_NEAR_CHATS", rng.choice((0, 0, 0, 2, 150)))
        monkeypatch.setattr(sessions, "_SEARCH_BATCH_CHATS", rng.choice(((1, 1), (1, 2), (2, 2), (50, 400))))
        filters = rng.choice(({}, {}, {"admin_only": True}, {"api_user_id": PREFIX + "user"}))
        for name in ("project_id", "profile_id"):
            if rng.random() < 0.3:
                filters = {**filters, name: PREFIX + rng.choice(("one", "two"))}
        found += _check(history.query(), rng.choice((1, 2, 5, 20)), rng.choice((0, 0, 1, 3, 10)), quotable, **filters)
    assert found


def _one_quote(history):
    """Chats whose messages come from one source, each at its own time."""
    shared = {s[0] for s in history.sessions if s[2] == PREFIX + "shared-sdk"}
    sdk = {s[2]: s[0] for s in history.sessions if s[2]}
    times = {}
    for source, rows, key, at in (("m", history.messages, 0, 3), ("s", history.entries, 1, 4), ("n", history.nodes, 0, 2)):
        for row in rows:
            times.setdefault(sdk.get(row[key], row[key]), []).append((source, row[at]))
    return {sid for sid, seen in times.items()
            if sid not in shared and len({source for source, _ in seen}) == 1 and len(set(seen)) == len(seen)}


NOTE = "<system-reminder>\n# Memory\nremembered\n</system-reminder>"
# A message as its text blocks, and what someone looks for in it.
SEAMS = {
    "two blocks": (["zebra crossing", "ahead of us"], "crossing ahead"),
    "an empty block between": (["zebra crossing", "", "ahead of us"], "crossing  ahead"),
    "a note as a block between": (["zebra crossing", NOTE, "ahead of us"], "crossing  ahead"),
    "a note at the end of a block": (["zebra crossing\n" + NOTE, "ahead of us"], "crossing ahead"),
    "a note in the middle": (["zebra crossing\n" + NOTE + "\nahead of us"], "zebra crossing\nahead"),
    "a note at the very start": ([NOTE + "\nzebra crossing"], "zebra crossing"),
    "words of a note": (["zebra crossing\n" + NOTE], "remembered"),
    "a note in a code fence": (["```\n" + NOTE + "\n```\nzebra"], "remembered"),
    "longer than what is looked up": (["zebra crossing far ahead of us, and then left"], "zebra crossing far ahead of us, and then left"),
    "longer than what is looked up, and other": (["zebra crossing far ahead of us, and then left"], "zebra crossing far ahead of us, and then right"),
    "over the border of a piece": (["x" * 24 + " zebra crossing"], "zebra crossing"),
    "over the border of a piece, and longer than its overlap": (
        ["x" * 24 + " zebra crossing far ahead of us"], "zebra crossing far ahead of us"),
    "capital letters": (["Zebra CROSSING É"], "zEBRA crossing É"),
    "a letter this database does not fold": (["zebra É"], "zebra é"),
    "wildcards": (["zebra 100% snake_case"], "100% snake_c"),
    "no wildcards": (["zebra 1000 snakescase"], "100% snake_c"),
    "too short to look up": (["zebra ab"], "ab"),
}


@pytest.mark.parametrize("state", ["whole", "marker", "cut off"])
@pytest.mark.parametrize("case", SEAMS)
def test_each_border_a_match_can_cross(small, monkeypatch, case, state):
    from app.db import base, session_recall, sessions

    texts, query = SEAMS[case]
    history = History.__new__(History)
    history.sessions, history.messages, history.entries, history.nodes = [], [], [], []
    for i, role in enumerate(("user", "assistant")):
        for source in "sn":
            sid = f"{PREFIX}{source}{i}"
            history.sessions.append((sid, None, sid, START, "active", None, None, None, None))
            if source == "s":
                content = [{"type": "text", "text": text} for text in texts]
                history.entries.append(("p", sid, None, Json({"type": role, "message": {"content": content}}), START))
            else:
                content = [{"kind": "text", "text": text} for text in texts]
                history.nodes.append((sid, "n", 1.0, Json({"role": role, "content": content})))
    history.store()
    if state != "whole":
        part = session_recall.PENDING if state == "marker" else session_recall.NATIVE_CAPPED_PART
        with base.get_db() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM session_recall_text WHERE session_id LIKE %s AND part > 0", (PREFIX + "%",))
            cur.execute("UPDATE session_recall_text SET part = %s, body = '' WHERE session_id LIKE %s", (part, PREFIX + "%"))
    for listed in (1, 20_000):
        for near in (0, 150):
            monkeypatch.setattr(sessions, "_SEARCH_LIST_ROWS", listed)
            monkeypatch.setattr(sessions, "_SEARCH_NEAR_CHATS", near)
            found = _check(query, 20, 0)
            assert (found == 0) == (case.startswith("no ") or case.endswith(("and other", "not fold"))), found


# The text blocks of a prompt, where the typed text ends in them, and whether "zebra crossing" is found.
PROMPTS = {
    "in one block": (["zebra crossing", NOTE], 14, True),
    "in one block, cut before the end": (["zebra crossing", NOTE], 13, False),
    "a space, then the border": (["zebra ", "crossing", NOTE], 14, True),
    "the border, then a space": (["zebra", " crossing", NOTE], 14, True),
    "within the second word": (["zebra cro", "ssing", NOTE], 14, True),
    "one letter in the second block": (["zebra crossin", "g", NOTE], 14, True),
    "two borders": (["zebra", " cros", "sing", NOTE], 14, True),
    "within the first word, as before": (["zeb", "ra crossing", NOTE], 14, False),
    "an empty block first": (["", "zebra crossing", NOTE], 14, True),
    "a block without text first": ([None, "zebra ", "crossing", NOTE], 14, True),
    "a border before the words": (["look, ", "a zebra crossing", NOTE], 22, True),
    "ends in the second block": (["zebra ", "crossing ahead", NOTE], 14, True),
    "ends in the second block, too early": (["zebra ", "crossing ahead", NOTE], 10, False),
    "no typed text ends here": (["zebra ", "crossing"], 99, False),
}


@pytest.mark.parametrize("case", PROMPTS)
def test_prompts_joined_from_blocks(small, monkeypatch, case):
    """Up to the recorded end of a prompt, its blocks are joined with nothing between them."""
    from app.db import sessions

    texts, end, found = PROMPTS[case]
    history = History.__new__(History)
    history.sessions, history.messages, history.entries, history.nodes = [], [], [], []
    # In page order: the prompt in a chat without a time, a plain match, the prompt, two plain matches, the prompt.
    for i, joined in enumerate((True, False, True, False, False, True)):
        sid = f"{PREFIX}prompt{i}"
        at = START - timedelta(days=i) if i else None
        history.sessions.append((sid, None, sid, at, "active", None, None, None, None))
        history.nodes.append((sid, "n", 1.0, Json(
            {"role": "user", "content": [{"kind": "text", "text": t} for t in texts], "submitted_prompt": end}
            if joined else {"role": "assistant", "content": [{"kind": "text", "text": "a zebra crossing"}]})))
    history.store()
    for listed, near, batches in ((20_000, 0, (50, 400)), (1, 0, (1, 2)), (20_000, 150, (50, 400))):
        monkeypatch.setattr(sessions, "_SEARCH_LIST_ROWS", listed)
        monkeypatch.setattr(sessions, "_SEARCH_NEAR_CHATS", near)
        monkeypatch.setattr(sessions, "_SEARCH_BATCH_CHATS", batches)
        for limit in (1, 2, 20):
            for offset in (0, 1, 4, 7):
                before = _before("zebra crossing")
                _check("zebra crossing", limit, offset, {row["id"] for row in before}, before)
        assert len(before) == (6 if found else 3)


@pytest.mark.parametrize("border, old, new", [(79, False, False), (80, False, True), (100, False, True), (101, True, True)])
def test_a_long_first_word_joined_from_blocks(monkeypatch, border, old, new):
    """Main misses it when the border is within its first 101 characters; the new search looks up 80."""
    from app.db import sessions

    text = "x" * 80 + "y" * 30 + " crossing"
    history = History.__new__(History)
    history.sessions, history.messages, history.entries, history.nodes = [], [], [], []
    for sid, day, message in (
        ("prompt", 1, {"role": "user", "submitted_prompt": len(text), "content": [
            {"kind": "text", "text": t} for t in (text[:border], text[border:], NOTE)]}),
        ("plain", 0, {"role": "assistant", "content": [{"kind": "text", "text": text}]}),
    ):
        sid = PREFIX + sid
        history.sessions.append((sid, None, sid, START + timedelta(days=day), "active", None, None, None, None))
        history.nodes.append((sid, "n", 1.0, Json(message)))
    history.store()
    assert [row["id"] for row in _before(text)] == [PREFIX + "prompt"] * old + [PREFIX + "plain"]
    for near in (0, 150):
        monkeypatch.setattr(sessions, "_SEARCH_NEAR_CHATS", near)
        assert _check(text, 1, 0) == _check(text, 20, 0) == 1 + new


@pytest.mark.parametrize("query", ["zebra", "ebra", "eb"])
@pytest.mark.parametrize("source", ["messages", "entries", "nodes"])
def test_a_list_that_is_cut_off_is_not_the_answer(monkeypatch, source, query):
    from app.db import sessions

    history = History.__new__(History)
    history.sessions, history.messages, history.entries, history.nodes = [], [], [], []
    for i in range(6):
        sid = f"{PREFIX}only{i}"
        history.sessions.append((sid, "Untitled", sid, START + timedelta(days=i), "active", None, None, None, None))
        row = {"messages": (sid, "assistant", "the zebra", START),
               "entries": ("p", sid, None, Json({"type": "assistant", "message": {"content": "the zebra"}}), START),
               "nodes": (sid, "n", 1.0, Json({"role": "assistant", "content": [{"kind": "text", "text": "the zebra"}]}))}
        getattr(history, source).append(row[source])
    history.store()
    monkeypatch.setattr(sessions, "_SEARCH_NEAR_CHATS", 0)
    for listed in (1, 5, 6, 7):
        monkeypatch.setattr(sessions, "_SEARCH_LIST_ROWS", listed)
        assert _check(query, 20, 0) == 6
        assert _check(query, 2, 3) == 3


def _row_of_chats(times, title=lambda i: "Untitled"):
    """A chat for each of ``times`` (days), all with the same words; every third has none of them."""
    history = History.__new__(History)
    history.sessions, history.messages, history.entries, history.nodes = [], [], [], []
    for i, day in enumerate(times):
        sid = f"{PREFIX}row{i:02}"
        history.sessions.append((sid, title(i), sid, START + timedelta(days=day), "active", None, None, None, None))
        history.messages.append((sid, "assistant", "nothing" if i % 3 == 2 else "the zebra", START))
    history.store()
    return history


# Looked up nowhere; and listed by the index, but in more rows than a list may have.
BY_CHAT = ["eb", "zebra"]


@pytest.mark.parametrize("query", BY_CHAT)
@pytest.mark.parametrize("batches", [(1, 1), (1, 2), (2, 2), (3, 3)])
def test_a_page_may_end_anywhere_in_a_batch(monkeypatch, batches, query):
    from app.db import sessions

    # Three chats at each time, and titles that match: neither shifts a border.
    _row_of_chats([i // 3 for i in range(12)], title=lambda i: "eb zebra" if i in (4, 7) else "Untitled")
    monkeypatch.setattr(sessions, "_SEARCH_BATCH_CHATS", batches)
    monkeypatch.setattr(sessions, "_SEARCH_LIST_ROWS", 1)
    monkeypatch.setattr(sessions, "_SEARCH_NEAR_CHATS", 0)
    for limit in (1, 2, 20):
        for offset in range(9):
            assert _check(query, limit, offset) == max(0, min(limit + 1, 8 - offset))


@pytest.fixture
def between_batches(monkeypatch):
    """``between_batches(act)`` searches chat by chat; ``act(n)`` runs before batch ``n``. Returns the ids."""
    from app.db import sessions

    class Stop(sessions.SearchStop):
        batch = -1

        def check(self):
            super().check()
            self.batch += 1  # the first check is that of the connection
            if self.batch:
                self.act(self.batch)
                super().check()

    def search(query, act, **page):
        stop.act = act
        return [row["id"] for row in sessions.search_sessions_paginated(query, stop=stop, **page)[0]]

    stop = search.stop = Stop()
    monkeypatch.setattr(sessions, "_SEARCH_BATCH_CHATS", (1, 1))
    monkeypatch.setattr(sessions, "_SEARCH_LIST_ROWS", 1)
    monkeypatch.setattr(sessions, "_SEARCH_NEAR_CHATS", 0)
    return search


@pytest.mark.parametrize("query", BY_CHAT)
def test_chats_that_change_between_two_batches(between_batches, query):
    """The page is that of the moment the search began."""
    from app.db import base

    _row_of_chats(range(9))
    want = [row["id"] for row in _before(query)]
    changes = {
        1: ("UPDATE sessions SET updated_at = now() WHERE id = %s", "row00"),  # from the end to the front
        2: ("UPDATE sessions SET updated_at = '2020-01-01' WHERE id = %s", "row07"),  # and the other way
        3: ("UPDATE sessions SET title = 'eb zebra' WHERE id = %s", "row03"),
        4: ("INSERT INTO sessions(id, title, updated_at) VALUES (%s, 'eb zebra', '2020-01-01')", "new"),
        5: ("DELETE FROM sessions WHERE id = %s", "row01"),
    }
    done = []

    def change(batch):
        if batch in changes:
            sql, sid = changes[batch]
            with base.get_db() as conn:
                conn.cursor().execute("SET LOCAL lock_timeout = '2s'")  # the search holds up no writer
                conn.cursor().execute(sql, (PREFIX + sid,))
            done.append(batch)

    assert between_batches(query, change) == want
    assert done == list(changes)
    with base.get_db() as conn:  # nothing of the snapshot stays with the connection
        cur = conn.cursor()
        cur.execute("SELECT current_setting('transaction_isolation') || current_setting('transaction_read_only') AS mode")
        assert cur.fetchone()["mode"] == "read committedoff"


@pytest.mark.parametrize("query", BY_CHAT)
def test_a_search_stops_between_two_batches(between_batches, query):
    from app.db import base

    _row_of_chats(range(9))
    batches = []

    def leave(batch):
        batches.append(batch)
        if batch == 3:
            between_batches.stop._stopped = True  # what stop() does first

    with pytest.raises(InterruptedError):
        between_batches(query, leave)
    assert batches == [1, 2, 3]
    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT count(*) AS n FROM pg_stat_activity WHERE datname = current_database() "
                    "AND state LIKE 'idle in transaction%'")
        assert cur.fetchone()["n"] == 0


def test_a_search_stops_while_it_looks_for_joined_prompts(between_batches):
    """Several words: each chat is looked at once more, also in batches."""
    from app.db import search_index

    _row_of_chats(range(9))
    batches = []

    def leave(batch):
        batches.append(batch)
        if batch == last:
            between_batches.stop._stopped = True  # what stop() does first

    last = None
    # The words are looked up in one statement, or with the search indexes in three steps:
    # the pieces of the newest chat, that chat, and the pieces of all others with those chats.
    before = 3 if search_index.ready() else 0
    assert between_batches("zebra qx", leave) == []
    assert batches == [*range(1, before + 10)]
    batches.clear()
    between_batches.stop.batch, last = -1, before + 4
    with pytest.raises(InterruptedError):
        between_batches("zebra qx", leave)
    assert batches == [*range(1, before + 5)]


def test_a_slow_batch_is_followed_by_a_smaller_one(monkeypatch):
    from types import SimpleNamespace

    from app.db import sessions

    _row_of_chats([0] * 40)
    seconds, now, sizes = iter([0.1, 0.1, 0.1, 5, 5, 0.5, 9, 9, 9, 9]), [0.0], []

    class Cursor:
        def __init__(self, cursor):
            self.cursor = cursor

        def __getattr__(self, name):
            return getattr(self.cursor, name)

        def execute(self, sql, params=None):
            self.cursor.execute(sql, params)
            if params and "batch" in params:
                sizes.append(len(params["batch"]))
                now[0] += next(seconds, 0.1)

    get_cursor = sessions.get_cursor
    monkeypatch.setattr(sessions, "get_cursor", lambda conn: Cursor(get_cursor(conn)))
    monkeypatch.setattr(sessions, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(sessions, "_SEARCH_BATCH_CHATS", (2, 8))
    assert sessions.search_sessions_paginated("qx") == ([], 0)
    assert sizes == [2, 4, 8, 8, 4, 2, 4, 2, 1, 1, 1, 2, 1]


def test_messages_imported_but_not_indexed_yet(small, monkeypatch):
    """Messages of a hand-off wait outside the word indexes: search leaves them out.

    Their pieces are promoted on their own, a few rows at a time. The old search
    missed a native message until the piece with the first word was promoted. This
    one finds it as soon as the message itself is: exactly what the old one finds
    once no piece waits.
    """
    from app.db import base, history_indexing, sessions
    from tests.db.test_history_indexing_postgres import finish_migration, hold_autovacuum

    # Without it an update makes every row an ordinary, indexed one.
    keep_state = f"SELECT set_config('{history_indexing.SETTING}', '1', true)"

    def _wait(cur, tables):
        cur.execute(keep_state)
        for table in tables:
            keys, column = history_indexing.TABLES[table][0], history_indexing.COLUMN
            cur.execute(f"UPDATE {table} SET {column} = abs(hashtext(concat({keys}))) %% 3 WHERE session_id LIKE %s",
                        (PREFIX + "%",))
        cur.execute(f"SELECT count(DISTINCT {column}) AS states FROM {tables[0]}")
        assert cur.fetchone()["states"] == 3

    hold_autovacuum()
    try:
        finish_migration()
        rng = random.Random(5)
        history = History(rng)
        while len(history.sessions) < 12:
            history = History(rng)
        history.store()
        with base.get_db() as conn:
            _wait(conn.cursor(), [table for table in history_indexing.TABLES if table != "session_recall_text"])
        asked = [(history.query(), rng.choice((2, 20)), rng.choice((0, 2))) for _ in range(120)]
        promoted = [_expected(query) for query, *_ in asked]
        with base.get_db() as conn:
            _wait(conn.cursor(), ["session_recall_text"])
        missed = 0
        for page, all_there in zip(asked, promoted):
            monkeypatch.setattr(sessions, "_SEARCH_LIST_ROWS", rng.choice((1, 10, 20_000)))
            monkeypatch.setattr(sessions, "_SEARCH_NEAR_CHATS", rng.choice((0, 150)))
            monkeypatch.setattr(sessions, "_SEARCH_BATCH_CHATS", rng.choice(((1, 2), (50, 400))))
            _check(*page, before=all_there)
            before = [row["id"] for row in _before(page[0])]
            now = [row["id"] for row in sessions.search_sessions_paginated(page[0], limit=1_000)[0]]
            assert now == [row["id"] for row in all_there], page
            assert [sid for sid in now if sid in before] == before, page
            missed += len(now) - len(before)
        assert missed
        # An older build promoted a message before its pieces: the pieces still count.
        with base.get_db() as conn:
            cur = conn.cursor()
            sid = PREFIX + "promoted"
            cur.execute("INSERT INTO sessions(id, sdk_session_id) VALUES (%s, %s)", (sid, sid))
            cur.execute("INSERT INTO session_store_entries(project_key, session_id, entry) VALUES ('p', %s, %s)",
                        (sid, Json({"type": "assistant", "message": {"content": "the zebra"}})))
            cur.execute(keep_state)
            cur.execute(f"UPDATE session_recall_text SET {history_indexing.COLUMN} = 1 WHERE session_id = %s", (sid,))
        for near in (0, 150):
            monkeypatch.setattr(sessions, "_SEARCH_LIST_ROWS", 20_000)
            monkeypatch.setattr(sessions, "_SEARCH_NEAR_CHATS", near)
            assert _check("ebra", 20, 0) == 1
    finally:
        hold_autovacuum(enabled=True)


@pytest.mark.parametrize("missing", ["backfill", "trigger", "tail index"])
def test_an_unfinished_search_table_is_not_used(monkeypatch, missing):
    from app.db import base, session_recall, sessions

    history = History(random.Random(3))
    history.store()
    with base.get_db() as conn:
        cur = conn.cursor()
        assert session_recall.native_search_ready(cur)
        cur.execute("DELETE FROM session_recall_text WHERE session_id LIKE %s", (PREFIX + "%",))
        cur.execute({"backfill": "UPDATE session_recall_backfill SET done = FALSE WHERE source = 's'",
                     "trigger": "DROP TRIGGER trg_session_recall_v3_entries ON session_store_entries",
                     "tail index": f"DROP INDEX {session_recall.NATIVE_TAIL_INDEX}"}[missing])
    used, unindexed = [], sessions._search_page_unindexed
    monkeypatch.setattr(sessions, "_search_page_unindexed", lambda *args: used.append(args) or unindexed(*args))
    try:
        assert sum(_check(history.query(), limit, offset) for limit in (2, 20) for offset in (0, 1, 30) for _ in range(5))
        assert used
    finally:
        with base.get_db() as conn:
            session_recall.install_objects(conn.cursor())
        session_recall.install_triggers()


def test_a_phrase_across_two_real_pieces(monkeypatch):
    """With the sizes the product uses: a border every 900 characters, 100 of overlap."""
    from app.db import sessions

    history = History(random.Random(5))
    phrase = "please look at the deploy cache of the second machine before you restart it again"
    for i, start in enumerate((880, 900, 940, 999, 1790)):
        sid = f"{PREFIX}long{i}"
        history.sessions.append((sid, "Untitled", sid, START, "active", None, None, None, None))
        text = "x" * (start - 1) + " " + phrase + " " + "y" * 1500
        history.nodes.append((sid, "n", float(i), Json({"role": "assistant", "content": [{"kind": "text", "text": text}]})))
        history.entries.append(("p", sid + "-s", None, Json({"type": "user", "message": {"content": text}}), START))
        history.sessions.append((sid + "-s", "Untitled", sid + "-s", START, "active", None, None, None, None))
    history.store()
    for near in (0, 150):
        monkeypatch.setattr(sessions, "_SEARCH_NEAR_CHATS", near)
        for query in (phrase, phrase[:79], phrase[:30], phrase[20:], phrase + " " + "y" * 100):
            assert _check(query, 20, 0) == 10


def test_a_stopped_search_ends_its_query_in_the_database(monkeypatch):
    import threading
    import time

    from psycopg2.errors import QueryCanceled

    from app.db import base, sessions

    def running():
        with base.get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT count(*) AS n FROM pg_stat_activity WHERE datname = current_database() "
                        "AND state = 'active' AND query LIKE 'SELECT pg_sleep%'")
            return cur.fetchone()["n"]

    def until(count):
        deadline = time.monotonic() + 10
        while running() != count:
            assert time.monotonic() < deadline
            time.sleep(0.02)

    def search():
        try:
            sessions.search_sessions_paginated("zebra", stop=stop)
        except Exception as exc:
            ended.append(exc)

    monkeypatch.setattr(sessions, "_search_content_page", lambda cursor, *_: cursor.execute("SELECT pg_sleep(60)"))
    stop, ended = sessions.SearchStop(), []
    thread = threading.Thread(target=search)
    thread.start()
    until(1)
    stop.stop()
    until(0)
    thread.join(10)
    assert [type(exc) for exc in ended] == [QueryCanceled]
    search()  # one that still waited for a connection
    assert isinstance(ended[1], InterruptedError) and not running()

"""SQL on ``session_events`` belongs to ``app.db.session_event_store``.

The old events of an idle chat are in ``session_event_blocks``. SQL written
elsewhere against ``session_events`` would work in every test that never packs a
chat, and show a packed one as if its history were lost. So each statement
outside the store is counted here, with why it stays right for a packed chat.
"""
import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FOLDERS = ("app", "scripts", "docker", "fluid/fluid")
STORE = "app/db/session_event_store.py"
NAME = r"session_event(?:s|_blocks)\b"
NAMED = re.compile(rf"\b(?:FROM|JOIN|INTO|UPDATE|ONLY|TABLE|ON|COPY|LOCK|EXISTS)\s+(?:public\.)?\"?{NAME}")
BARE = re.compile(rf"\"?{NAME}\"?(?:\s+\w+)?")
OPEN = re.compile(r"\b(?:FROM|JOIN|INTO|UPDATE|ONLY|TABLE|COPY|LOCK|EXISTS)\s+$")

# file -> (statements that name the table, statements that take a table from a
# variable, why both are right when events of the chat are in blocks)
ALLOWED = {
    "app/core/provider/fluid_pg_store.py": (4, 9, "search: the text of packed events is in session_recall_text, and "
                                                  "session_event_store.packed_text_sql adds what the rows would say"),
    "app/core/spending_limits.py": (1, 0, "usage of running attempts; packed events are added for chats packed since"),
    "app/core/streaming_status.py": (1, 0, "chats streaming now; one with packed events of the kind is read again"),
    "app/db/agent_chat.py": (1, 0, "posts of the last day; the event only breaks a tie in their order"),
    "app/db/agent_posts.py": (1, 0, "a cheap first cut that packed events pass; the store then decides"),
    "app/db/background_tasks.py": (1, 0, "the newest event, which is always a row"),
    "app/db/database.py": (4, 17, "creates the table; an old migration that runs before any event can be packed; the "
                                  "variables never hold it"),
    "app/db/history_indexing.py": (0, 11, "indexes and marks the rows; one still to be marked is not packed"),
    "app/db/network.py": (3, 4, "inserts new events; operations are kept, never pruned, when their event is packed"),
    "app/db/profiles.py": (0, 1, "the variable holds three other tables"),
    "app/db/recall_index_retirement.py": (0, 3, "drops an unused column and unused indexes; reads no event"),
    "app/db/schema_postgres.py": (3, 2, "creates the table and its indexes; the variables hold tables of transcripts"),
    "app/db/session_events.py": (23, 0, "appends; the first and the last row, which are always rows; and rewrites, "
                                        "each after make_writable or between two blocks"),
    "app/db/session_message_windows.py": (4, 0, "one statement that refuses a chat with blocks; the caller then folds "
                                                "the whole log"),
    "app/db/session_questions.py": (2, 0, "the first row, which is always a row"),
    "app/db/session_recall.py": (3, 17, "the search projection's triggers and backfill; blocks have their own pass"),
    "app/db/sessions.py": (1, 18, "the first row, always a row; the variables hold other tables, and the event log is "
                                  "deleted through the store"),
    "app/db/table_rebuild.py": (0, 31, "copies whole rows into a new table and proves the copy equal; it answers no "
                                       "question about a chat"),
    "app/network/catalog.py": (3, 1, "the highest seq, always a row, and whether a row is past the published one; the "
                                     "variable is never the event log"),
    "app/network/engine.py": (3, 14, "is an arriving event here: blocks are asked too; a single event is changed after "
                                     "make_writable"),
    "app/network/handoff.py": (1, 4, "the highest seq; a log is sent through the store, and received after "
                                     "make_writable"),
    "app/network/startup.py": (0, 3, "the variables hold tables with an owner_device_id"),
    "app/network/transcripts.py": (2, 0, "the highest seq; and replacing a whole log, after make_writable"),
    "scripts/network_migrate.py": (1, 3, "the highest seq; a log is exported through the store"),
    "scripts/perf/agent_load.py": (3, 0, "a load test on its own fresh database"),
    "scripts/perf/sync_bench.py": (1, 0, "a benchmark on its own fresh database"),
    "scripts/profile_catalog_owner_reads.py": (0, 1, "a read-only profile of the owner-ordered scan, which skips events"),
}


def _documentation(tree) -> set[int]:
    return {id(node.body[0].value) for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body and isinstance(node.body[0], ast.Expr)}


def statements(source: str) -> tuple[int, int]:
    """How often the file's strings name the table in SQL, and how often SQL in
    it takes its table from a variable that could hold that name: the file has
    the bare name too, or asks a sync collection for its ``.table``."""
    tree = ast.parse(source)
    skip = _documentation(tree)
    named, bare, variables = 0, False, []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            named += len(NAMED.findall(node.value))
            bare = bare or bool(BARE.fullmatch(node.value.strip()))
        elif isinstance(node, ast.JoinedStr):
            variables += [part.value for text, part in zip(node.values, node.values[1:])
                          if isinstance(text, ast.Constant) and OPEN.search(text.value)
                          and isinstance(part, ast.FormattedValue)]
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            text = node.left.right if isinstance(node.left, ast.BinOp) else node.left
            if isinstance(text, ast.Constant) and isinstance(text.value, str) and OPEN.search(text.value):
                variables.append(node.right)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod) or (
                isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "format"):
            text = node.left if isinstance(node, ast.BinOp) else node.func.value
            if isinstance(text, ast.Constant) and isinstance(text.value, str) and re.search(
                    r"\b(?:FROM|JOIN|INTO|UPDATE|TABLE) (?:%s|\{)", text.value):
                variables.append(node)
    return named, sum(bare or getattr(value, "attr", None) == "table" for value in variables)


def _files(*needles: str):
    for folder in FOLDERS:
        for path in (ROOT / folder).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if any(needle in text for needle in needles):
                yield path.relative_to(ROOT).as_posix(), text


def test_every_statement_on_the_events_outside_the_store_is_accounted_for():
    found = {name: counts for name, text in _files("session_event", ".table")
             if name != STORE and any(counts := statements(text))}
    unexpected = {name: counts for name, counts in found.items() if counts != ALLOWED.get(name, (0, 0))[:2]}
    assert not unexpected, (
        f"{unexpected} (named, variable): read and write session_events through app.db.session_event_store. "
        "SQL on the table itself misses the events of packed chats. If only rows that always stay live matter "
        "(see its docstring), say so in ALLOWED.")
    assert found.keys() == ALLOWED.keys(), "an entry of the allow-list is no longer needed"


@pytest.mark.parametrize("source, counts", [
    ('cur.execute("SELECT payload FROM session_events WHERE x")', (1, 0)),
    ('cur.execute("""SELECT 1 FROM a JOIN\n   session_events e ON 1=1""")', (1, 0)),
    ('cur.execute(f"DELETE FROM session_events WHERE x IN ({marks})")', (1, 0)),
    ('cur.execute("SELECT data FROM session_event_blocks")', (1, 0)),
    ('TABLE = "session_events"\ncur.execute(f"SELECT 1 FROM {TABLE}")', (0, 1)),
    ('TABLE = "session_events e"\ncur.execute(f"SELECT 1 FROM {TABLE}")', (0, 1)),
    ('T = ("turns", "session_events")\nfor t in T:\n    cur.execute("DELETE FROM " + t + " WHERE x")', (0, 1)),
    ('T = "session_events"\ncur.execute("DELETE FROM %s" % T)', (0, 1)),
    ('T = "session_events"\ncur.execute("DELETE FROM {}".format(T))', (0, 1)),
    ('cur.execute(f"SELECT * FROM {coll.table}")', (0, 1)),
    ('cur.execute(f"SELECT * FROM {table}")', (0, 0)),
    ('cur.execute("SELECT 1 FROM session_event_counters")', (0, 0)),
    ('def f():\n    """Reads FROM session_events."""\n    # FROM session_events', (0, 0)),
])
def test_the_guard_sees_sql_and_variables_but_not_prose(source, counts):
    assert statements(source) == counts


def _table_constants() -> set[str]:
    from app.db import session_event_store

    return {name for name, value in vars(session_event_store).items()
            if name != "__doc__" and isinstance(value, str) and re.search(rf"\b{NAME}", value)}


def borrowed(source: str) -> int:
    """Uses of the store's own table names: SQL built with one elsewhere would
    escape the count above."""
    tree, constants, store = ast.parse(source), _table_constants(), {"session_event_store"}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            store |= {name.asname for name in node.names if name.asname and name.name.endswith("session_event_store")}

    def is_store(node) -> bool:
        return getattr(node, "id", None) in store or getattr(node, "attr", None) == "session_event_store"

    taken = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("session_event_store"):
            taken += any(name.name in constants | {"*"} for name in node.names)
        elif isinstance(node, ast.Attribute):
            taken += node.attr in constants and is_store(node.value)
        elif isinstance(node, ast.Call) and getattr(node.func, "id", None) in ("getattr", "vars") and node.args:
            taken += is_store(node.args[0])
    return taken


def test_no_other_module_takes_a_table_name_from_the_store():
    found = {name: count for name, text in _files("session_event_store") if (count := borrowed(text))}
    assert found == {}, "call a function of app.db.session_event_store instead"


@pytest.mark.parametrize("source, count", [
    ("from app.db.session_event_store import ROWS", 1),
    ("from app.db.session_event_store import *", 1),
    ('from app.db import session_event_store as s\nx = f"SELECT 1 FROM {s.BLOCKS}"', 1),
    ("import app.db.session_event_store\napp.db.session_event_store.ROWS", 1),
    ('from app.db import session_event_store as s\ngetattr(s, "ROWS")', 1),
    ("from app.db import session_event_store as s\ns.read(cur, chat)", 0),
])
def test_the_guard_sees_a_borrowed_table_name(source, count):
    assert borrowed(source) == count


# The sync versions of packed events are in the blocks too. A reader of one
# asks app.db.network (get_record, records_for_ids); these files hold SQL on
# sync_records for the reason given.
VERSIONS = {
    "app/core/session_orchestration.py": "records of chats",
    "app/db/network.py": "the accessor itself",
    "app/db/profiles.py": "records of agents",
    "app/db/session_event_store.py": "packs, unpacks and reads the versions of events",
    "app/db/usage_snapshots.py": "records of usage",
    "app/network/catalog.py": "records of chats, and of events past the highest seq, which are never packed",
    "app/network/engine.py": "records of other collections; a state copy asks session_event_store.versions_after",
    "app/network/nested_secret_sync.py": "records of presence",
    "app/network/session_active.py": "records of the active lane",
    "app/network/transcripts.py": "deletes the records of a log it replaces, after make_writable",
    "scripts/profile_catalog_owner_reads.py": "a read-only profile",
}


def _touches_versions(source: str) -> bool:
    tree = ast.parse(source)
    skip = _documentation(tree)
    return any(re.search(r"\b(?:FROM|JOIN|INTO|UPDATE) sync_records\b", node.value) for node in ast.walk(tree)
               if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip)


def test_every_file_with_sql_on_sync_records_is_accounted_for():
    assert {name for name, text in _files("sync_records") if _touches_versions(text)} == set(VERSIONS)

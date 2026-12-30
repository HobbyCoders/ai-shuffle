"""Only ``app.db.fluid_event_store`` may name the fluid event tables in code.

An idle chat's old events are in ``fluid_session_event_blocks``. SQL written
elsewhere against ``fluid_session_events`` would work in every test that never
packs a chat, and show a packed one as if its history were lost.
"""
import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TABLES = ("fluid_session_events", "fluid_session_event_blocks")
OWNER = "app/db/fluid_event_store.py"

# file -> (how many string constants may name a table, why that is no read or write)
ALLOWED = {
    "app/db/schema_postgres.py": (2, "creates the two tables"),
    "app/db/database.py": (1, "the v77 rename, which runs before the tables are created"),
    "app/db/table_rebuild.py": (1, "the list of tables whose files it shrinks: it copies whole rows, proves the copy "
                                   "equal, and answers no question about a chat"),
    "app/network/handoff.py": (2, "the log's name in the hand-off format; the store reads and writes it"),
    "scripts/network_migrate.py": (2, "the log's name in a bundle, and whether an old database has blocks at all"),
}


def named(source: str) -> list[int]:
    """Lines of the string constants, other than docstrings, that name a table."""
    tree = ast.parse(source)
    documentation = {
        id(node.body[0].value) for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body and isinstance(node.body[0], ast.Expr)}
    return sorted(node.lineno for node in ast.walk(tree)
                  if isinstance(node, ast.Constant) and isinstance(node.value, str)
                  and id(node) not in documentation and any(table in node.value for table in TABLES))


def test_no_other_module_names_the_event_tables():
    found = {}
    for folder in ("app", "scripts", "docker", "fluid/fluid"):
        for path in (ROOT / folder).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if any(table in text for table in TABLES) and (lines := named(text)):
                found[path.relative_to(ROOT).as_posix()] = lines
    found.pop(OWNER)
    unexpected = {name: lines for name, lines in found.items() if len(lines) != ALLOWED.get(name, (0,))[0]}
    assert not unexpected, (
        f"{unexpected}: read and write the fluid event log through app.db.fluid_event_store. "
        "SQL on the table itself misses the events of packed chats.")
    assert found.keys() == ALLOWED.keys(), "an entry of the allow-list is no longer needed"


@pytest.mark.parametrize("source, count", [
    ('cur.execute("SELECT event FROM fluid_session_events")', 1),
    ('cur.execute(f"DELETE FROM fluid_session_events WHERE x IN ({marks})")', 1),
    ('for table in ("fluid_sessions", "fluid_session_events"):\n    drop(table)', 1),
    ('def f():\n    """Reads fluid_session_events."""\n    # fluid_session_events', 0),
])
def test_the_guard_sees_sql_and_table_lists_but_not_prose(source, count):
    assert len(named(source)) == count


def table_constants() -> set[str]:
    """The names in the store that hold a table's name, alone or inside SQL."""
    from app.db import fluid_event_store
    return {name for name, value in vars(fluid_event_store).items()
            if name != "__doc__" and isinstance(value, str) and any(table in value for table in TABLES)}


def borrowed(source: str) -> list[int]:
    """Lines that take such a constant out of the store: with it, SQL elsewhere
    would name a table without the check above seeing it."""
    tree, constants, store = ast.parse(source), table_constants(), {"fluid_event_store"}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            store |= {name.asname for name in node.names if name.asname and name.name.endswith("fluid_event_store")}

    def is_store(node) -> bool:
        return getattr(node, "id", None) in store or getattr(node, "attr", None) == "fluid_event_store"

    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("fluid_event_store"):
            taken = any(name.name in constants | {"*"} for name in node.names)
        elif isinstance(node, ast.Attribute):
            taken = node.attr in constants and is_store(node.value)
        elif isinstance(node, ast.Call):  # getattr(store, "ROWS"), vars(store)
            taken = getattr(node.func, "id", None) in ("getattr", "vars") and node.args and is_store(node.args[0])
        else:
            continue
        if taken:
            lines.append(node.lineno)
    return sorted(lines)


def test_no_other_module_takes_a_table_name_from_the_store():
    found = {}
    for folder in ("app", "scripts", "docker", "fluid/fluid"):
        for path in (ROOT / folder).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if "fluid_event_store" in text and (lines := borrowed(text)):
                found[path.relative_to(ROOT).as_posix()] = lines
    assert not found, f"{found}: call a function of app.db.fluid_event_store instead"


@pytest.mark.parametrize("source, count", [
    ("from app.db.fluid_event_store import ROWS", 1),
    ("from app.db.fluid_event_store import BLOCKS as T", 1),
    ("from app.db.fluid_event_store import *", 1),
    ("from app.db.fluid_event_store import _COMPACT_USAGE_SQL", 1),
    ('from app.db import fluid_event_store\nx = f"SELECT 1 FROM {fluid_event_store.ROWS}"', 1),
    ("from app.db import fluid_event_store as s\ns.BLOCKS", 1),
    ("import app.db.fluid_event_store as s\ns.ROWS", 1),
    ("import app.db.fluid_event_store\napp.db.fluid_event_store.ROWS", 1),
    ('from app.db import fluid_event_store as s\ngetattr(s, "ROWS")', 1),
    ("from app.db.fluid_event_store import read\nfrom app.db import fluid_event_store as s\ns.read(cur, sid)", 0),
    ("grid.ROWS", 0),
])
def test_the_guard_sees_a_borrowed_table_name(source, count):
    assert len(borrowed(source)) == count

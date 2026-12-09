"""fetch_one/fetch_all run on the db they are given; every caller passes its own get_db.

Tests patch ``get_db`` per module, so a helper that opened ``base.get_db`` itself
would silently bypass those patches.
"""

import ast
from contextlib import contextmanager
from pathlib import Path

from app.db import base


def test_helpers_run_on_the_given_db_and_pass_execute_args_through():
    calls = []

    class Cursor:
        def execute(self, *args):
            calls.append(args)

        def fetchone(self):
            return None if calls[-1][0] == "MISS" else {"id": 1}

        def fetchall(self):
            return [] if calls[-1][0] == "MISS" else [{"id": 1}, {"id": 2}]

    @contextmanager
    def db():
        yield type("Conn", (), {"cursor": lambda self: Cursor()})()

    assert base.fetch_one(db, "ONE") == {"id": 1}
    assert base.fetch_one(db, "MISS") is None
    assert base.fetch_one(db, "ARGS", ("a",), convert=lambda row: row["id"]) == 1
    assert base.fetch_all(db, "ALL", ("b",)) == [{"id": 1}, {"id": 2}]
    assert base.fetch_all(db, "MISS") == []
    # No params means execute(sql) alone, exactly as the inlined blocks called it.
    assert calls == [("ONE",), ("MISS",), ("ARGS", ("a",)), ("ALL", ("b",)), ("MISS",)]


def test_every_caller_passes_its_own_module_get_db():
    callers = 0
    for path in sorted(Path(base.__file__).parent.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) in {"fetch_one", "fetch_all"}:
                callers += 1
                first = node.args[0] if node.args else None
                assert isinstance(first, ast.Name) and first.id == "get_db", f"{path.name}:{node.lineno}"
    assert callers

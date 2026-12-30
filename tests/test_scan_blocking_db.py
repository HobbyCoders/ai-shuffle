"""Unit tests for the blocking-DB scanner (scripts/scan_blocking_db.py).

The scanner is the only thing standing between a careless `db.get_x()` in an
`async def` and a stalled event loop in production, so its detection rules get
their own fixtures rather than being trusted against the live tree.
"""

import textwrap

import pytest

from scripts.scan_blocking_db import scan_source


def _calls(src: str) -> list[str]:
    return [f["call"] for f in scan_source(textwrap.dedent(src), "fixture.py")]


def test_module_alias_import_is_detected():
    """`from app.db import database as db` — the alias, not the module name."""
    assert _calls(
        """
        from app.db import database as db

        async def handler():
            return db.get_session("s1")
        """
    ) == ["db.get_session"]


def test_bare_function_import_is_detected():
    """`from app.db.error_logs import record_error` — no module alias at all."""
    assert _calls(
        """
        from app.db.error_logs import record_error

        async def handler():
            record_error("boom")
        """
    ) == ["record_error()"]


def test_import_module_as_alias_is_detected():
    assert _calls(
        """
        import app.db.turns as turns_db

        async def handler():
            turns_db.get_turn(1)
        """
    ) == ["turns_db.get_turn"]


def test_async_database_alias_is_not_flagged():
    """adb.* is already the offloaded facade."""
    assert (
        _calls(
            """
            from app.db import async_database as adb

            async def handler():
                return await adb.get_session("s1")
            """
        )
        == []
    )


def test_run_sync_call_site_is_not_flagged():
    assert (
        _calls(
            """
            from app.db import database as db
            from app.db.async_database import run_sync

            async def handler():
                return await run_sync(db.get_session, "s1")
            """
        )
        == []
    )


def test_call_inside_sync_closure_is_not_flagged():
    """The innermost enclosing function wins; run_sync's closure body is sync."""
    assert (
        _calls(
            """
            from app.db import database as db
            from app.db.async_database import run_sync

            async def handler():
                def _work():
                    return db.get_session("s1")

                return await run_sync(_work)
            """
        )
        == []
    )


def test_sync_def_is_not_flagged():
    assert (
        _calls(
            """
            from app.db import database as db

            def handler():
                return db.get_session("s1")
            """
        )
        == []
    )


def test_waiting_longer_is_not_a_query_but_a_query_inside_it_is():
    source = """
        from app.db import database as db
        from app.db.base import patient_checkouts

        async def handler():
            with patient_checkouts():
                return db.get_session("s1")
        """
    assert _calls(source) == ["db.get_session"]


def test_allowlisted_helpers_are_not_flagged():
    assert (
        _calls(
            """
            from app.db import database as db
            from app.db.mobile_hub import public_device_id

            async def handler():
                public_device_id()
                return db.pool_stats()
            """
        )
        == []
    )


def test_non_db_imports_are_ignored():
    assert (
        _calls(
            """
            from app.core import database

            async def handler():
                return database.get_session("s1")
            """
        )
        == []
    )


def test_finding_records_line_and_handler():
    findings = scan_source(
        textwrap.dedent(
            """
            from app.db import database as db

            async def my_handler():
                return db.get_session("s1")
            """
        ),
        "fixture.py",
    )
    assert len(findings) == 1
    assert findings[0]["handler"] == "my_handler"
    assert findings[0]["line"] == 5
    assert findings[0]["file"] == "fixture.py"


@pytest.mark.parametrize(("imports", "call", "expected"), [
    ("from app.db.turns import get_turn as parse_jsonb", "parse_jsonb(1)", "parse_jsonb()"),
    ("from app.db.turns import parse_jsonb as decode", "decode('null')", "decode()"),
    ("from app.db import turns as db", "db.parse_jsonb('null')", "db.parse_jsonb"),
    ("import app.db.turns as db", "db.parse_jsonb('null')", "db.parse_jsonb"),
    ("from app.db import base as db", "db.get_db()", "db.get_db"),
])
def test_jsonb_exception_does_not_hide_queries_or_other_modules(imports, call, expected):
    source = f"{imports}\n\nasync def handler():\n    {call}\n"
    assert _calls(source) == [expected]


@pytest.mark.parametrize(("raw", "expected"), [
    ('{"epoch": 1}', {"epoch": 1}),
    ('[1, null]', [1, None]),
    ('"text"', "text"),
    ("null", None),
    ("invalid json", None),
    ("", None),
    (None, None),
    ({"epoch": 1}, {"epoch": 1}),
    ([1, None], [1, None]),
    (42, 42),
])
def test_actual_jsonb_decoder_is_pure_and_preserves_passthrough(raw, expected, monkeypatch):
    from app.db import base

    def no_db(*args, **kwargs):
        pytest.fail("the exempt JSON decoder must not access the database")
    monkeypatch.setattr(base, "get_db", no_db)
    decoded = base.parse_jsonb(raw)
    assert decoded == expected
    if not isinstance(raw, str):
        assert decoded is raw


def test_rebound_decoder_reports_the_actual_sync_query_call():
    findings = scan_source(
        "from app.db.base import parse_jsonb\n"
        "from app.db.turns import get_turn\n"
        "parse_jsonb = get_turn\n"
        "async def handler():\n"
        "    parse_jsonb('turn-id')\n",
        "rebinding.py",
    )
    assert findings == [{"file": "rebinding.py", "line": 5,
                         "call": "parse_jsonb()", "handler": "handler"}]


@pytest.mark.parametrize(("imports", "call", "expected"), [
    ("from app.db import watches as store", "any(store.budget_paused(r) for r in rows)", []),
    ("from app.db.watches import budget_paused", "budget_paused(row)", []),
    ("from app.db import watches as store", "store.resume_budget_paused('w')", ["store.resume_budget_paused"]),
    ("from app.db import watches as store", "store.list_watches()", ["store.list_watches"]),
    ("from app.db.turns import get_turn as budget_paused", "budget_paused('t')", ["budget_paused()"]),
])
def test_only_the_pure_budget_pause_check_is_exempt(imports, call, expected):
    source = f"{imports}\n\nasync def handler(rows, row):\n    {call}\n"
    assert _calls(source) == expected


@pytest.mark.parametrize(("row", "expected"), [
    ({"status": "paused", "reason": "Daily budget reached (including reserved in-flight cost)"}, True),
    ({"status": "active", "reason": "Daily budget reached (including reserved in-flight cost)"}, False),
    ({"status": "paused", "reason": "Paused by you"}, False),
    ({"status": "paused"}, False),
])
def test_actual_budget_pause_check_is_pure(row, expected, monkeypatch):
    from app.db import base, watches

    def no_db(*args, **kwargs):
        pytest.fail("the exempt budget pause check must not access the database")
    monkeypatch.setattr(base, "get_db", no_db)
    monkeypatch.setattr(watches, "get_db", no_db)
    assert watches.budget_paused(row) is expected


@pytest.mark.parametrize(("payload", "expected"), [
    ({"question_answer_human_input": False}, {"automatic": True}),
    ('{"question_answer_human_input": false}', {"automatic": True}),
    ({"question_answer_human_input": True}, {}),
    (None, {}),
])
def test_the_steer_origin_check_is_pure(payload, expected, monkeypatch):
    """It runs on the event loop inside a sync helper, which the scan cannot see."""
    from app.core.session_runtime import _steer_automatic
    from app.db import base, turns

    def no_db(*args, **kwargs):
        pytest.fail("the steer origin check must not access the database")
    monkeypatch.setattr(base, "get_db", no_db)
    monkeypatch.setattr(turns, "get_db", no_db)
    monkeypatch.setattr(turns, "get_lease_db", no_db)
    assert _steer_automatic({"payload": payload}) == expected


@pytest.mark.parametrize(("imports", "call", "expected"), [
    ("from app.db.sessions import settings_for", "settings_for(row, owner=True)", []),
    ("from app.db.sessions import get_session as settings_for", "settings_for('s')", ["settings_for()"]),
    ("from app.db import sessions as store", "store.settings_of('s')", ["store.settings_of"]),
])
def test_only_the_settings_pick_of_a_row_in_hand_is_exempt(imports, call, expected):
    assert _calls(f"{imports}\n\nasync def handler(row):\n    {call}\n") == expected


_KEYS_CHAT = {"api_user_id": "k", "permission_mode": "plan", "away_mode": None,
              "owner_permission_mode": "acceptEdits", "owner_away_mode": "on"}


@pytest.mark.parametrize(("row", "owner", "expected"), [
    (_KEYS_CHAT, True, ("acceptEdits", "on")),
    (_KEYS_CHAT, False, ("plan", None)),
    ({**_KEYS_CHAT, "is_worker": True}, True, ("plan", None)),
    ({**_KEYS_CHAT, "api_user_id": None}, True, ("plan", None)),
    ({"api_user_id": "k"}, True, (None, None)),
])
def test_the_settings_of_a_session_row_are_pure(row, owner, expected, monkeypatch):
    from app.db import base, sessions

    def no_db(*args, **kwargs):
        pytest.fail("the exempt settings pick must not access the database")
    monkeypatch.setattr(base, "get_db", no_db)
    monkeypatch.setattr(sessions, "get_db", no_db)
    settings = sessions.settings_for(row, owner=owner)
    assert (settings["permission_mode"], settings["away_mode"]) == expected
    assert sessions.settings_for(None, owner=owner) is None

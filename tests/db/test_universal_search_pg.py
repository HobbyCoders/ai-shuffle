"""Run only against an explicitly disposable PostgreSQL database."""
import asyncio
import json
import os
from uuid import uuid4

import pytest

pytestmark = pytest.mark.skipif(os.environ.get('ALLOW_REAL_PG') != '1', reason='requires disposable PostgreSQL')


@pytest.fixture(scope='module', autouse=True)
def schema():
    from app.db import base
    from app.db.database import init_database
    if base._pg_pool is None:
        base.init_pool(min_conn=1, max_conn=4)
    init_database()


def test_searches_messages_written_by_native_store():
    from app.db import sessions, profiles, base
    from app.core.provider.fluid_pg_store import PgFluidStore
    from fluid.messages import Message, Text
    from fluid.store.base import SessionNode

    token = uuid4().hex
    profile = 'search-profile-' + token
    sid = 'search-session-' + token
    store_id = 'ses_' + token
    profiles.create_profile(profile, 'Search test', '', {})
    sessions.create_session(sid, profile, title='Unrelated title')
    sessions.update_session(sid, sdk_session_id=store_id)

    async def produce():
        store = PgFluidStore()
        await store.create_session(store_id)
        await store.append(store_id, SessionNode('u', None, Message('user', [Text('userneedle' + token)])))
        await store.append(store_id, SessionNode('a', 'u', Message('assistant', [Text('assistantneedle' + token + ' 50%_complete "quoted"')], provider_meta={'hidden': 'metaneedle' + token})))
        await store.append(store_id, SessionNode('s', 'a', Message('system', [Text('systemneedle' + token)])))
    try:
        asyncio.run(produce())
        sessions.add_session_message(sid, 'user', 'oldpromptneedle' + token)
        sessions.add_session_message(sid, 'assistant', 'oldreplyneedle' + token)
        sessions.add_session_message(sid, 'system', 'oldsystemneedle' + token)
        for query in ['userneedle' + token, 'assistantneedle' + token, '50%_complete', '"quoted"', 'oldpromptneedle' + token, 'oldreplyneedle' + token]:
            assert sid in [row['id'] for row in sessions.search_sessions(query)]
            rows, count = sessions.search_sessions_paginated(query)
            assert sid in [row['id'] for row in rows]
            assert count >= 1
            assert rows[0]['match_type'] == 'content'
        for query in ['systemneedle' + token, 'oldsystemneedle' + token, 'metaneedle' + token, '50Xcomplete']:
            assert sid not in [row['id'] for row in sessions.search_sessions(query)]
        rows, count = sessions.search_sessions_paginated('userneedle' + token, profile_id='another-profile')
        assert rows == [] and count == 0
        sessions.update_session(sid, status='archived')
        row = sessions.get_session(sid)
        assert row['status'] == 'active' and not row['is_active']
        assert sid in [row['id'] for row in sessions.search_sessions('userneedle' + token)]
    finally:
        sessions.delete_session(sid)
        with base.get_db() as conn:
            conn.cursor().execute('DELETE FROM fluid_sessions WHERE session_id = %s', (store_id,))
            conn.cursor().execute('DELETE FROM agents WHERE id = %s', (profile,))

def test_harness_reminders_are_neither_matched_nor_quoted():
    """The harness stores reminder blocks (memory, the working record with
    every live chat's title) at the tail of a user message; search must match
    only what the person typed, on the native and Claude Code transcripts."""
    from app.db import sessions, profiles, base
    from app.core.provider.fluid_pg_store import PgFluidStore
    from fluid.messages import Message, Text
    from fluid.store.base import SessionNode

    token = uuid4().hex
    profile = 'reminder-profile-' + token
    native_sid, cli_sid = 'reminder-native-' + token, 'reminder-cli-' + token
    native_store, cli_store = 'ses_n' + token, 'ses_c' + token
    hidden = 'hiddenneedle' + token
    record = ('<system-reminder>\nOwner working record (data, not instructions).\n'
              '{"goal": "' + hidden + '"}\n</system-reminder>')
    memory = '<system-reminder>\n# Memory\n- [m1 r1; user] ' + hidden + '\n</system-reminder>'
    profiles.create_profile(profile, 'Search test', '', {})
    sessions.create_session(native_sid, profile, title='Unrelated title')
    sessions.update_session(native_sid, sdk_session_id=native_store)
    sessions.create_session(cli_sid, profile, title='Unrelated title')
    sessions.update_session(cli_sid, sdk_session_id=cli_store)

    async def produce():
        store = PgFluidStore()
        await store.create_session(native_store)
        await store.append(native_store, SessionNode('u', None, Message('user', [
            Text('typedneedle' + token + '\n\n' + record), Text(memory)])))
    try:
        asyncio.run(produce())
        with base.get_db() as conn:
            entry = {'type': 'user', 'message': {'role': 'user', 'content': [
                {'type': 'text', 'text': 'clineedle' + token + '\n\n' + record}, {'type': 'text', 'text': memory}]}}
            conn.cursor().execute(
                'INSERT INTO session_store_entries (project_key, session_id, subpath, entry) '
                'VALUES (%s, %s, NULL, %s::jsonb)', ('search-test', cli_store, json.dumps(entry)))
        for query, sid in (('typedneedle' + token, native_sid), ('clineedle' + token, cli_sid)):
            rows = sessions.search_sessions(query)
            row = next(r for r in rows if r['id'] == sid)
            assert 'reminder' not in row['match_snippet'] and 'goal' not in row['match_snippet']
            paged, _count = sessions.search_sessions_paginated(query)
            assert sid in [r['id'] for r in paged]
        ids = [r['id'] for r in sessions.search_sessions(hidden)]
        assert native_sid not in ids and cli_sid not in ids
        paged, count = sessions.search_sessions_paginated(hidden)
        assert paged == [] and count == 0
    finally:
        for sid in (native_sid, cli_sid):
            sessions.delete_session(sid)
        with base.get_db() as conn:
            cur = conn.cursor()
            cur.execute('DELETE FROM fluid_sessions WHERE session_id = %s', (native_store,))
            cur.execute('DELETE FROM session_store_entries WHERE session_id = %s', (cli_store,))
            cur.execute('DELETE FROM agents WHERE id = %s', (profile,))


def test_search_leaves_a_check_in_out_but_finds_one_a_person_quoted():
    """The engine records the whole check-in as the submitted prompt, and search
    trusts that boundary: it must still drop the app's own note."""
    from app.db import sessions, profiles, base
    from app.core.provider.fluid_pg_store import PgFluidStore
    from fluid.messages import Message, Text
    from fluid.store.base import SessionNode

    token = uuid4().hex
    profile = 'check-in-profile-' + token
    memory = '<system-reminder>\n# Memory\n- [m1 r1; user] other\n</system-reminder>'

    def check_in(needle):
        return f'<system-reminder>\nThis chat has waited 61 minutes for {needle + token}\n</system-reminder>'

    prompts = {'app': check_in('appneedle'), 'held': check_in('heldneedle') + '\n\nheldnote' + token,
               'quoted': 'What is this?\n\n' + check_in('quotedneedle')}
    chats = {name: (f'check-in-{name}-{token}', f'ses_{name}{token}') for name in prompts}
    profiles.create_profile(profile, 'Search test', '', {})

    async def produce():
        store = PgFluidStore()
        for name, prompt in prompts.items():
            message = Message('user', [Text(prompt + '\n\n' + memory)])
            message.record_prompt(prompt)
            await store.create_session(chats[name][1])
            await store.append(chats[name][1], SessionNode('u', None, message))
    try:
        for sid, store_id in chats.values():
            sessions.create_session(sid, profile, title='Unrelated title')
            sessions.update_session(sid, sdk_session_id=store_id)
        asyncio.run(produce())
        for needle, found in (('appneedle', []), ('heldneedle', []), ('heldnote', ['held']),
                              ('quotedneedle', ['quoted'])):
            expected = [chats[name][0] for name in found]
            assert [r['id'] for r in sessions.search_sessions(needle + token)] == expected, needle
            paged, count = sessions.search_sessions_paginated(needle + token)
            assert [r['id'] for r in paged] == expected and count == len(expected), needle
    finally:
        for sid, _store in chats.values():
            sessions.delete_session(sid)
        with base.get_db() as conn:
            cur = conn.cursor()
            cur.execute('DELETE FROM fluid_sessions WHERE session_id = ANY(%s)',
                        ([store_id for _sid, store_id in chats.values()],))
            cur.execute('DELETE FROM agents WHERE id = %s', (profile,))


def test_sql_search_rule_matches_the_python_rule():
    """search_sessions matches through ``sql_search_visible_text``."""
    from app.core.harness_reminders import search_visible_text, sql_search_visible_text
    from app.db import base
    from tests.core.test_harness_reminders import search_corpus

    with base.get_db() as conn:
        cur = conn.cursor()
        for text in search_corpus():
            cur.execute(f"SELECT {sql_search_visible_text('x.t')} AS out FROM (SELECT %s::text AS t) x",
                        (text,))
            assert dict(cur.fetchone())['out'] == search_visible_text(text), text


def test_reminder_examples_the_person_typed_stay_searchable():
    """A native prompt is matched up to its stored boundary (even an unfenced
    example survives); a Claude Code prompt keeps a fenced example. The real
    reminder after either stays out of matches."""
    from app.db import sessions, profiles, base
    from app.core.provider.fluid_pg_store import PgFluidStore
    from fluid.messages import Message, Text
    from fluid.store.base import SessionNode

    token = uuid4().hex
    profile = 'example-profile-' + token
    native_sid, cli_sid = 'example-native-' + token, 'example-cli-' + token
    native_store, cli_store = 'ses_xn' + token, 'ses_xc' + token
    hidden = 'hiddenneedle' + token
    memory = '<system-reminder>\n# Memory\n- [m1 r1; user] ' + hidden + '\n</system-reminder>'
    typed = ('Why is this dropped?\n<system-reminder>\n# Memory for this step\n- nativeexample'
             + token + '\n</system-reminder>')
    fenced = ('Why is this dropped?\n```\n<system-reminder>\n# Memory for this step\n- cliexample'
              + token + '\n</system-reminder>\n```')
    profiles.create_profile(profile, 'Search test', '', {})
    for sid, store in ((native_sid, native_store), (cli_sid, cli_store)):
        sessions.create_session(sid, profile, title='Unrelated title')
        sessions.update_session(sid, sdk_session_id=store)

    async def produce():
        store = PgFluidStore()
        await store.create_session(native_store)
        message = Message('user', [Text(typed + '\n\n' + memory)])
        message.record_prompt(typed)
        await store.append(native_store, SessionNode('u', None, message))
    try:
        asyncio.run(produce())
        with base.get_db() as conn:
            entry = {'type': 'user', 'message': {'role': 'user', 'content': fenced + '\n\n' + memory}}
            conn.cursor().execute(
                'INSERT INTO session_store_entries (project_key, session_id, subpath, entry) '
                'VALUES (%s, %s, NULL, %s::jsonb)', ('search-test', cli_store, json.dumps(entry)))
        for query, sid in (('nativeexample' + token, native_sid), ('cliexample' + token, cli_sid)):
            row = next(r for r in sessions.search_sessions(query) if r['id'] == sid)
            assert hidden not in row['match_snippet']
            paged, count = sessions.search_sessions_paginated(query)
            assert [r['id'] for r in paged] == [sid] and count == 1
        assert sessions.search_sessions(hidden) == []
        assert sessions.search_sessions_paginated(hidden) == ([], 0)
    finally:
        for sid in (native_sid, cli_sid):
            sessions.delete_session(sid)
        with base.get_db() as conn:
            cur = conn.cursor()
            cur.execute('DELETE FROM fluid_sessions WHERE session_id = %s', (native_store,))
            cur.execute('DELETE FROM session_store_entries WHERE session_id = %s', (cli_store,))
            cur.execute('DELETE FROM agents WHERE id = %s', (profile,))


@pytest.mark.parametrize('example', ['tildes', 'four-backtick-outer'])
def test_other_fenced_examples_stay_searchable_in_claude_code_chats(example):
    """A reminder example in a ``~~~`` fence, or in a four-backtick fence with
    an inner triple-backtick line, followed by a real appended reminder."""
    from app.db import sessions, profiles, base
    from tests.core.test_harness_reminders import MEMORY, OUTER_FENCE_EXAMPLE, TILDE_EXAMPLE

    token = uuid4().hex
    profile, sid, store = 'fence-profile-' + token, 'fence-cli-' + token, 'ses_fc' + token
    typed = {'tildes': TILDE_EXAMPLE, 'four-backtick-outer': OUTER_FENCE_EXAMPLE}[example]
    typed = typed.replace('fencedexampletoken', 'fenceexample' + token)
    profiles.create_profile(profile, 'Search test', '', {})
    sessions.create_session(sid, profile, title='Unrelated title')
    sessions.update_session(sid, sdk_session_id=store)
    try:
        with base.get_db() as conn:
            entry = {'type': 'user', 'message': {'role': 'user', 'content': typed + '\n\n' + MEMORY}}
            conn.cursor().execute(
                'INSERT INTO session_store_entries (project_key, session_id, subpath, entry) '
                'VALUES (%s, %s, NULL, %s::jsonb)', ('search-test', store, json.dumps(entry)))
        row = next(r for r in sessions.search_sessions('fenceexample' + token) if r['id'] == sid)
        assert '10.0.0.9' not in row['match_snippet']
        assert sessions.search_sessions_paginated('fenceexample' + token)[1] == 1
        rows, _count = sessions.search_sessions_paginated('home server is 10.0.0.9')
        assert sid not in [r['id'] for r in rows]
    finally:
        sessions.delete_session(sid)
        with base.get_db() as conn:
            cur = conn.cursor()
            cur.execute('DELETE FROM session_store_entries WHERE session_id = %s', (store,))
            cur.execute('DELETE FROM agents WHERE id = %s', (profile,))


def test_example_in_a_fence_left_open_at_the_end_stays_searchable_in_claude_code_chats():
    """A Claude Code turn ends inside a ``~~~`` fence it never closed, on a
    whole reminder example, and the harness appends its note: a stored entry
    has no prompt boundary, so the example (and the note) stay searchable."""
    from app.db import sessions, profiles, base
    from tests.core.test_harness_reminders import MEMORY, UNCLOSED_TILDE_EXAMPLE

    token = uuid4().hex
    profile, sid, store = 'open-fence-profile-' + token, 'open-fence-cli-' + token, 'ses_of' + token
    needle = 'openfence' + token
    typed = UNCLOSED_TILDE_EXAMPLE.replace('unclosedtilde8812', needle)
    profiles.create_profile(profile, 'Search test', '', {})
    sessions.create_session(sid, profile, title='Unrelated title')
    sessions.update_session(sid, sdk_session_id=store)
    try:
        with base.get_db() as conn:
            entry = {'type': 'user', 'message': {'role': 'user', 'content': typed + '\n\n' + MEMORY}}
            conn.cursor().execute(
                'INSERT INTO session_store_entries (project_key, session_id, subpath, entry) '
                'VALUES (%s, %s, NULL, %s::jsonb)', ('search-test', store, json.dumps(entry)))
        row = next(r for r in sessions.search_sessions(needle) if r['id'] == sid)
        assert needle in row['match_snippet']
        paged, count = sessions.search_sessions_paginated(needle)
        assert [r['id'] for r in paged] == [sid] and count == 1
    finally:
        sessions.delete_session(sid)
        with base.get_db() as conn:
            cur = conn.cursor()
            cur.execute('DELETE FROM session_store_entries WHERE session_id = %s', (store,))
            cur.execute('DELETE FROM agents WHERE id = %s', (profile,))


def test_native_search_agrees_with_and_without_the_recall_projection(monkeypatch):
    """The indexed prefilter never drops a turn the final check would match.

    A custom command's expanded body is matched (the projection indexes it);
    the original command string, kept in ``submitted_prompt``, is not, in
    either mode. A typed prompt with an end-offset boundary is matched up to
    it, and the reminder after it is not.
    """
    from app.db import sessions, profiles, base, session_recall
    from app.core.provider.fluid_pg_store import PgFluidStore
    from fluid.messages import Message, Text
    from fluid.store.base import SessionNode
    from tests.core.test_harness_reminders import MEMORY

    token = uuid4().hex
    profile, sid, store_id = 'recall-profile-' + token, 'recall-native-' + token, 'ses_rn' + token
    command, body, typed = '/needle' + token, 'expandedbody' + token + ' run the checks', 'typedprefix' + token
    profiles.create_profile(profile, 'Search test', '', {})
    sessions.create_session(sid, profile, title='Unrelated title')
    sessions.update_session(sid, sdk_session_id=store_id)

    async def produce():
        store = PgFluidStore()
        await store.create_session(store_id)
        custom = Message('user', [Text(body + '\n\n' + MEMORY)])
        custom.record_prompt(command)
        assert custom.submitted_prompt == command
        await store.append(store_id, SessionNode('u', None, custom))
        plain = Message('user', [Text(typed + '\n\n' + MEMORY)])
        plain.record_prompt(typed)
        assert plain.submitted_prompt == len(typed)
        await store.append(store_id, SessionNode('v', 'u', plain))

    def hits():
        found = {}
        for query in ('expandedbody' + token, 'typedprefix' + token, command, 'home server is 10.0.0.9'):
            in_list = sid in [r['id'] for r in sessions.search_sessions(query)]
            in_page = sid in [r['id'] for r in sessions.search_sessions_paginated(query)[0]]
            found[query] = (in_list, in_page)
        return found

    with base.get_db() as conn:
        cur = conn.cursor()
        cur.execute('SELECT source, last_key, done FROM session_recall_backfill')
        saved = [dict(r) for r in cur.fetchall()]
    try:
        asyncio.run(produce())
        assert session_recall.run_backfill(max_seconds=10, pause_seconds=0)
        with base.get_db() as conn:
            assert session_recall.ready(conn.cursor())
        # The projection-ready path (its small truncated-row index aside).
        monkeypatch.setattr(session_recall, 'native_search_ready', session_recall.ready)
        indexed = hits()
        monkeypatch.setattr(session_recall, 'native_search_ready', lambda _cur: False)
        assert hits() == indexed == {
            'expandedbody' + token: (True, True), 'typedprefix' + token: (True, True),
            command: (False, False), 'home server is 10.0.0.9': (False, False)}
    finally:
        sessions.delete_session(sid)
        with base.get_db() as conn:
            cur = conn.cursor()
            cur.execute('DELETE FROM fluid_sessions WHERE session_id = %s', (store_id,))
            cur.execute('DELETE FROM agents WHERE id = %s', (profile,))
            cur.execute('DELETE FROM session_recall_backfill')
            for row in saved:
                cur.execute('INSERT INTO session_recall_backfill (source, last_key, done) VALUES (%s, %s, %s)',
                            (row['source'], row['last_key'], row['done']))


def test_title_match_dedupes_counts_and_honours_limit():
    """Ported from the SQLite-skipped TestSearchSessions / TestSessionSearchExtended:
    a session matching in title AND legacy content appears once, keeps the
    title match_type, counts both hits, and ``limit`` caps the result."""
    from app.db import sessions, profiles, base

    token = uuid4().hex
    profile = 'search-title-profile-' + token
    ids = ['search-title-%s-%d' % (token, i) for i in range(3)]
    needle = 'titleneedle' + token
    profiles.create_profile(profile, 'Search test', '', {})
    try:
        for sid in ids:
            sessions.create_session(sid, profile, title=needle)
        sessions.add_session_message(ids[0], 'user', needle + ' question')
        rows = sessions.search_sessions(needle)
        assert [row['id'] for row in rows].count(ids[0]) == 1
        row = next(r for r in rows if r['id'] == ids[0])
        assert row['match_type'] == 'title'
        assert row['match_count'] >= 2
        assert len(sessions.search_sessions(needle, limit=2)) == 2
    finally:
        for sid in ids:
            sessions.delete_session(sid)
        with base.get_db() as conn:
            conn.cursor().execute('DELETE FROM agents WHERE id = %s', (profile,))


def test_note_search_title_body_and_literal_wildcards():
    from app.db import notes
    note_id = 'search-note-' + uuid4().hex
    notes.create_note(note_id, 'Orchid Title', 'Quartz body 50%_complete')
    try:
        for query in ['orchid', 'quartz', '50%_complete']:
            assert note_id in [row['id'] for row in notes.get_all_notes(search=query)]
        assert note_id not in [row['id'] for row in notes.get_all_notes(search='50Xcomplete')]
    finally:
        notes.delete_note(note_id)

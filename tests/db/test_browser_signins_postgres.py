"""Browser and phone sign-in decisions that arrive at the same moment, on real row locks (#2264)."""
import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.config import settings
from app.core.models import DeviceCapabilities
from app.db import base, browser_signins, database, mobile_hub
from tests.db.postgres_harness import pg_schema as pg_schema, requires_real_pg

pytestmark = requires_real_pg

ROUNDS = 12
SERVER, ACCOUNT = str(uuid4()), str(uuid4())
SCOPES = ['controller', 'web:session']


@pytest.fixture(autouse=True)
def tables(pg_schema):
    with base.get_db() as conn:
        browser_signins.create_schema(conn.cursor())
    yield
    with base.get_db() as conn:
        c = conn.cursor()
        for table in ('owner_browser_signins', 'mobile_worker_confirmations', 'mobile_worker_authorizations',
                      'mobile_install_proofs', 'mobile_devices', 'paired_clients'):
            c.execute(f'DELETE FROM {table}')


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def at_once(*calls):
    """Run the calls together; a refusal comes back as its ValueError."""
    barrier = Barrier(len(calls))

    def run(call):
        barrier.wait(10)
        try:
            return call()
        except ValueError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        return [f.result(timeout=30) for f in [pool.submit(run, call) for call in calls]]


def open_sign_in():
    proof = uuid4().hex
    until = datetime.now(timezone.utc) + timedelta(minutes=10)
    # Each from its own address: the limit per address has its own test.
    browser_signins.reserve(proof, SERVER, 'K7M-4PX', 'Safari on iPhone', 'address ' + proof, until)
    browser_signins.opened(proof, 'request', until)
    return proof


def info(platform):
    return SimpleNamespace(platform=platform, capabilities=DeviceCapabilities())


def enroll(proof, hub_device_id=None):
    return mobile_hub.enroll(
        {'server_id': SERVER, 'account_id': ACCOUNT, 'device_id': hub_device_id or str(uuid4()),
         'device_name': 'Safari on iPhone'}, info('browser'), digest(uuid4().hex),
        datetime.now(timezone.utc) + timedelta(minutes=15), SCOPES, scoped=True, browser_signin=proof)


def waiting_browser():
    proof = open_sign_in()
    return proof, mobile_hub.ownership(enroll(proof))


def collect(proof, owner):
    token = digest(uuid4().hex)
    done = browser_signins.collect(proof, owner, token, datetime.now(timezone.utc) + timedelta(days=90))
    return token if done else None


def record(owner):
    return database.get_paired_client(owner['paired_client_id']), database.get_mobile_device(owner['device_id'])


def test_only_three_of_six_browsers_that_finish_together_wait(monkeypatch):
    count = browser_signins.undecided

    def slow_count(cursor):
        found = count(cursor)
        time.sleep(0.15)  # Long enough for the others to count too, if nothing stops them.
        return found

    monkeypatch.setattr(browser_signins, 'undecided', slow_count)
    proofs = [open_sign_in() for _ in range(6)]
    results = at_once(*(lambda p=p: enroll(p) for p in proofs))
    refused = [r for r in results if isinstance(r, browser_signins.SignInsFull)]
    assert len(refused) == 3 and len(browser_signins.waiting()) == 3
    # A refused one leaves nothing behind.
    with base.get_db() as conn:
        c = conn.cursor()
        for table in ('paired_clients', 'mobile_devices', 'mobile_worker_authorizations'):
            c.execute(f'SELECT COUNT(*) AS n FROM {table}')
            assert c.fetchone()['n'] == 3


def test_one_address_opens_three_sign_ins_however_many_start_together():
    for index in range(ROUNDS):
        address, until = f'198.51.100.{index + 1}', datetime.now(timezone.utc) + timedelta(minutes=10)
        results = at_once(*(lambda: browser_signins.reserve(
            uuid4().hex, SERVER, 'K7M-4PX', 'Safari on iPhone', address, until) for _ in range(5)))
        assert sum(isinstance(r, browser_signins.TooManyOpen) for r in results) == 2


def test_one_sign_in_enrolls_one_device_however_often_it_is_sent():
    for _ in range(ROUNDS):
        proof = open_sign_in()
        results = at_once(*(lambda: enroll(proof) for _ in range(4)))
        [device_id] = [r for r in results if isinstance(r, str)]
        assert mobile_hub.ownership(device_id)
        browser_signins.remove(proof)


def test_another_enrollment_never_changes_a_browser_while_it_is_approved():
    for _ in range(ROUNDS):
        proof, owner = waiting_browser()
        _, before = record(owner)
        again = {'server_id': SERVER, 'account_id': ACCOUNT, 'device_id': owner['hub_device_id'], 'device_name': 'Phone'}
        results = at_once(
            lambda: mobile_hub.confirm_device(owner, True, mobile_record_id=before['id']),
            *(lambda: mobile_hub.enroll(again, info('android'), digest(uuid4().hex),
                                        datetime.now(timezone.utc) + timedelta(days=90), SCOPES, scoped=True,
                                        install_proof_hash=digest(uuid4().hex)) for _ in range(3)))
        assert results[0] == 'approved' and all(isinstance(r, ValueError) for r in results[1:])
        _, after = record(owner)
        assert {k: after[k] for k in ('id', 'platform', 'api_key_hash')} == {k: before[k] for k in ('id', 'platform', 'api_key_hash')}
        assert collect(proof, owner)


def test_an_approved_browser_collects_one_session():
    for _ in range(ROUNDS):
        proof, owner = waiting_browser()
        mobile_hub.confirm_device(owner, True)
        tokens = [t for t in at_once(*(lambda: collect(proof, owner) for _ in range(5))) if t]
        assert len(tokens) == 1 and record(owner)[0]['session_token_hash'] == tokens[0]


def test_deny_wins_over_allow():
    for _ in range(ROUNDS):
        proof, owner = waiting_browser()
        at_once(lambda: mobile_hub.confirm_device(owner, True), lambda: mobile_hub.confirm_device(owner, False))
        assert mobile_hub.confirmation(owner) == 'denied' and collect(proof, owner) is None


def test_revoke_wins_over_allow_and_collect():
    for _ in range(ROUNDS):
        proof, owner = waiting_browser()
        mobile_hub.confirm_device(owner, True)
        at_once(lambda: collect(proof, owner), lambda: mobile_hub.confirm_device(owner, True),
                lambda: database.revoke_paired_client(owner['paired_client_id']))
        client, device = record(owner)
        assert client['revoked_at'] and device['revoked_at'] and not client['session_token_hash']
        assert collect(proof, owner) is None


def test_an_ended_sign_in_is_never_approved_afterwards():
    for _ in range(ROUNDS):
        proof, owner = waiting_browser()
        at_once(lambda: mobile_hub.confirm_device(owner, True), lambda: browser_signins.remove(proof))
        with pytest.raises(ValueError):
            mobile_hub.confirm_device(owner, True)
        assert collect(proof, owner) is None


# ── New phones wait in the same places ──────────────────────────────────────

def new_phone(proof=None):
    return mobile_hub.ownership(mobile_hub.enroll(
        {'server_id': SERVER, 'account_id': ACCOUNT, 'device_id': str(uuid4()), 'device_name': 'Phone'},
        info('android'), digest(uuid4().hex), datetime.now(timezone.utc) + timedelta(days=90), SCOPES, scoped=True,
        install_proof_hash=proof))


def ask(owner, code=None):
    return browser_signins.ask(owner, code or uuid4().hex[:7], '198.51.100.7',
                               datetime.now(timezone.utc) + timedelta(minutes=15))


def test_only_three_of_six_devices_that_ask_together_wait(monkeypatch):
    count = browser_signins.undecided

    def slow_count(cursor):
        found = count(cursor)
        time.sleep(0.15)
        return found

    monkeypatch.setattr(browser_signins, 'undecided', slow_count)
    phones, proofs = [new_phone() for _ in range(4)], [open_sign_in() for _ in range(2)]
    results = at_once(*(lambda p=p: ask(p) for p in phones), *(lambda p=p: enroll(p) for p in proofs))
    assert sum(isinstance(r, browser_signins.SignInsFull) for r in results) == 3
    assert len(browser_signins.waiting()) == 3


def test_one_phone_that_asks_many_times_at_once_has_one_code():
    for _ in range(ROUNDS):
        owner = new_phone()
        results = at_once(*(lambda: ask(owner) for _ in range(5)))
        assert len({row['match_code'] for row, _ in results}) == 1
        assert sum(new for _, new in results) == 1
        mobile_hub.confirm_device(owner, False)


def test_a_decided_phone_never_waits_again():
    for approved in (True, False) * (ROUNDS // 2):
        owner = new_phone()
        ask(owner)
        results = at_once(lambda: mobile_hub.confirm_device(owner, approved), *(lambda: ask(owner) for _ in range(4)))
        assert results[0] == ('approved' if approved else 'denied')
        assert ask(owner) is None and owner['device_id'] not in browser_signins.waiting()


def test_deny_and_revoke_win_over_allow_for_a_phone():
    for _ in range(ROUNDS):
        owner = new_phone()
        ask(owner)
        at_once(lambda: mobile_hub.confirm_device(owner, True), lambda: mobile_hub.confirm_device(owner, False),
                lambda: ask(owner))
        assert mobile_hub.confirmation(owner) == 'denied'
        other = new_phone()
        ask(other)
        at_once(lambda: mobile_hub.confirm_device(other, True), lambda: ask(other),
                lambda: database.revoke_paired_client(other['paired_client_id']))
        assert record(other)[0]['revoked_at'] and other['device_id'] not in browser_signins.waiting()


def test_an_approval_never_reaches_a_record_that_replaced_the_one_on_screen():
    """The owner allows a removed phone's old entry while the phone signs in again."""
    for _ in range(ROUNDS):
        proof = digest(uuid4().hex)
        owner = new_phone(proof)
        ask(owner, 'OLD-222')
        _, seen = record(owner)
        database.revoke_paired_client(owner['paired_client_id'])
        again = {'server_id': SERVER, 'account_id': ACCOUNT, 'device_id': owner['hub_device_id'], 'device_name': 'Phone'}
        key = digest(uuid4().hex)
        results = at_once(
            lambda: mobile_hub.confirm_device(owner, True, mobile_record_id=seen['id'], match_code='OLD-222'),
            lambda: mobile_hub.enroll(again, info('android'), key, datetime.now(timezone.utc) + timedelta(days=90),
                                      SCOPES, scoped=True, install_proof_hash=proof))
        assert isinstance(results[0], ValueError)
        assert record(owner)[1]['api_key_hash'] == key and mobile_hub.confirmation(owner) == 'pending'


def test_an_approval_never_answers_a_request_that_replaced_the_one_on_screen():
    for _ in range(ROUNDS):
        owner = new_phone()
        ask(owner, 'OLD-222')
        with base.get_db() as conn:
            conn.cursor().execute('UPDATE owner_browser_signins SET expires_at=%s WHERE device_id=%s',
                                  (datetime.now(timezone.utc).isoformat(), owner['device_id']))
        results = at_once(lambda: mobile_hub.confirm_device(owner, True, match_code='OLD-222'),
                          lambda: ask(owner, 'NEW-333'))
        assert isinstance(results[0], ValueError) and mobile_hub.confirmation(owner) == 'pending'
        assert results[1][0]['match_code'] == 'NEW-333'
        assert mobile_hub.confirm_device(owner, True, match_code='NEW-333') == 'approved'


def test_a_phone_keeps_its_key_during_other_sign_ins():
    for _ in range(ROUNDS):
        owner = new_phone()
        _, before = record(owner)
        again = {'server_id': SERVER, 'account_id': ACCOUNT, 'device_id': owner['hub_device_id'], 'device_name': 'Phone'}
        results = at_once(*(lambda: mobile_hub.enroll(
            again, info('android'), digest(uuid4().hex), datetime.now(timezone.utc) + timedelta(days=90),
            SCOPES, scoped=True, install_proof_hash=digest(uuid4().hex)) for _ in range(3)))
        assert all(isinstance(r, ValueError) for r in results)
        assert record(owner)[1]['api_key_hash'] == before['api_key_hash']


def test_two_starts_at_once_keep_the_phones_in_use_once():
    owner = new_phone()
    marker = database.PHONES_IN_USE_MARKER + str(settings.effective_instance_id)
    mobile_hub.bind('https://hub.example.com', SERVER, 'secret', 'managed:' + str(settings.effective_instance_id))
    with base.get_db() as conn:
        conn.cursor().execute('DELETE FROM system_settings WHERE key=%s', (marker,))
    try:
        assert at_once(database.init_database, database.init_database) == [None, None]
        assert mobile_hub.confirmation(owner) == 'approved'
        later = new_phone()
        database.init_database()
        assert mobile_hub.confirmation(later) == 'pending'
    finally:
        with base.get_db() as conn:
            conn.cursor().execute('DELETE FROM mobile_worker_bindings WHERE server_id=%s', (SERVER,))
            conn.cursor().execute('DELETE FROM system_settings WHERE key=%s', (mobile_hub.secret_key(),))


@pytest.mark.parametrize('older_link', [False, True])
def test_the_device_list_leaves_out_another_workers_phones(older_link):
    owner = new_phone()
    mobile_hub.confirm_device(owner, True)
    assert owner['device_id'] not in mobile_hub.devices_not_in_use_here()
    with base.get_db() as conn:
        if older_link:
            conn.cursor().execute("INSERT INTO mobile_hub_binding VALUES (1, 'https://hub.example.com', %s, 'managed:other', TRUE)", (SERVER,))
        else:
            conn.cursor().execute("""INSERT INTO mobile_worker_bindings (instance_id, hub_url, server_id, linked_by, active)
                VALUES ('other', 'https://hub.example.com', %s, 'managed:other', TRUE)""", (SERVER,))
    try:
        assert owner['device_id'] in mobile_hub.devices_not_in_use_here()
    finally:
        with base.get_db() as conn:
            conn.cursor().execute('DELETE FROM mobile_hub_binding')
            conn.cursor().execute("DELETE FROM mobile_worker_bindings WHERE instance_id='other'")

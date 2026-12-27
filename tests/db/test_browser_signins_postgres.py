"""Browser sign-in decisions that arrive at the same moment, on real row locks (#2264)."""
import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest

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

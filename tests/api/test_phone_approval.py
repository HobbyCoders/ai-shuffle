"""A new phone needs one approval on the worker, like a browser at the remote address.

The phone enrolls through the real routes and listener split, against a local
stand-in for the account service.
"""
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.routing import APIRoute
from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocketDisconnect

from app.api import mobile_hub as hub_routes, push
from app.core import account_device_cleanup, account_hub, encryption, owner_auth
from app.core.config import settings
from app.core.models import DeviceCapabilities
from app.db import browser_signins, database, mobile as mobile_db, mobile_hub as hub_store, notifications
from tests.api.fake_account_hub import ACCOUNT, SERVER
from tests.api.test_browser_signin import (
    app as app,
    browser,
    decide,
    hub as hub,
    is_owner,
    local_owner,
    requests_seen,
    signed_in_browser,
    wait_for_approval,
)

# What released apps recognize; they show their waiting message for this text only.
WAITING = 'Confirm this device on the worker before connecting'
OPENING = ('/api/v1/mobile/key/renew', '/api/v1/mobile/web-session/reservations', '/api/v1/mobile/web-session')
INSTANCE = 'browser-signin-install'
PROOF = 'p' * 43


@pytest.fixture(autouse=True)
def fresh_limits(app):
    hub_routes._limiter.reset()
    app.include_router(push.router)


class Phone:
    def __init__(self, app, hub, *, name='Phone', device=None, proof=PROOF):
        self.hub, self.name, self.proof = hub, name, proof
        self.http = browser(app, ip='198.51.100.77', agent='AIShuffle-Android')
        self.device = device
        self.key = None

    def enroll(self):
        self.device, ticket = self.hub.phone_ticket(self.device, self.name)
        response = self.http.post('/api/v1/mobile/hub/enroll', json={
            'ticket': ticket, **({'install_proof': self.proof} if self.proof else {}), 'device_info': {
                'device_id': self.device, 'device_name': self.name, 'platform': 'android', 'capabilities': {}}})
        if response.status_code == 200:
            self.key = response.json()['api_key']
        return response

    def post(self, path, key=None, **headers):
        self.http.cookies.clear()
        return self.http.post(path, headers={'Authorization': 'Bearer ' + (key or self.key), **headers})

    def open(self):
        """As every app does: renew the key first, then ask for a session."""
        renewed = self.post(OPENING[0])
        return renewed if renewed.status_code != 200 else self.post(OPENING[2])

    @property
    def local_id(self):
        return hub_store.local_device_id(SERVER, self.device)

    @property
    def owner(self):
        return hub_store.ownership(self.local_id)


def new_phone(app, hub, **kwargs):
    phone = Phone(app, hub, **kwargs)
    response = phone.enroll()
    assert response.status_code == 200, response.text
    return phone


def request_of(owner, phone):
    return next(r for r in requests_seen(owner) if r['device_id'] == phone.local_id)


def approved_phone(app, hub, **kwargs):
    phone = new_phone(app, hub, **kwargs)
    assert phone.open().status_code == 403
    owner = local_owner(app)
    assert decide(owner, request_of(owner, phone)).status_code == 200
    return phone


def bells():
    return [n for n in notifications.list_notifications('admin') if n['category'] == 'browser_sign_in']


# ── The whole path ──────────────────────────────────────────────────────────

def test_new_phone_waits_is_allowed_and_is_revoked(app, hub):
    owner, phone = local_owner(app), Phone(app, hub, name='Pixel')
    enrolled = phone.enroll()
    assert enrolled.status_code == 200 and enrolled.json()['confirmation'] == 'pending'
    # Signing in alone shows the owner nothing yet; opening the worker does.
    assert bells() == [] and browser_signins.waiting() == {}

    refused = phone.open()
    assert refused.status_code == 403 and refused.headers['cache-control'] == 'no-store'
    answer = refused.json()
    assert answer['detail'] == WAITING
    item = request_of(owner, phone)
    assert (item['confirmation'], item['device_name'], item['hub_device_id']) == ('pending', 'Pixel', phone.device)
    assert item['browser_sign_in']['match_code'] == answer['match_code']
    assert item['browser_sign_in']['client_ip'] == '198.51.100.77'
    # A request, not a device yet. The bell carries no code.
    assert owner.get('/api/v1/pairing/clients').json()['clients'] == []
    assert owner.get('/api/v1/mobile/hub/account').json()['devices'] == []
    [bell] = bells()
    assert bell['title'] == 'A phone wants to sign in' and answer['match_code'] not in bell['message']
    assert bell['message'].startswith('A phone signed in with your HobbyCoders account')
    assert bell['message'].endswith('It calls itself "Pixel".')

    # Trying again keeps the same code and does not ring twice.
    for path in OPENING:
        again = phone.post(path)
        assert again.status_code == 403 and again.json()['match_code'] == answer['match_code']
    assert len(bells()) == 1

    assert decide(owner, item).status_code == 200
    # The key it already had works now, without a new sign-in.
    session = phone.open()
    assert session.status_code == 200, session.text
    client = browser(app, headers={'Authorization': 'Bearer ' + session.json()['session_token']})
    assert is_owner(client)
    assert browser_signins.waiting() == {}
    [listed] = owner.get('/api/v1/pairing/clients').json()['clients']
    assert listed['device_name'] == 'Pixel'

    assert owner.delete('/api/v1/pairing/clients/' + listed['id']).status_code == 204
    assert phone.open().status_code == 401
    assert not is_owner(client)


def test_denied_phone_is_out_for_good(app, hub):
    owner, phone = local_owner(app), new_phone(app, hub)
    phone.open()
    item = request_of(owner, phone)
    assert decide(owner, item, approved=False).status_code == 200
    assert browser_signins.waiting() == {}
    assert owner.get('/api/v1/pairing/clients').json()['clients'] == []
    for path in OPENING:
        answer = phone.post(path)
        assert answer.status_code == 403
        assert answer.json()['detail'] == 'This device was denied by the worker owner'
    assert decide(owner, item).status_code == 409
    assert phone.enroll().status_code == 409
    assert browser_signins.waiting() == {} and len(bells()) == 1


def test_account_and_time_never_approve_a_phone(app, hub):
    phone = new_phone(app, hub)
    for _ in range(3):
        assert phone.open().status_code == 403
        account_hub.reset_verification_cache()
    # The hub's own words are not a decision here either.
    assert hub_store.confirmation(phone.owner) == 'pending'
    client = database.get_paired_client(phone.owner['paired_client_id'])
    assert client['session_token_hash'] is None
    # Enrolling again with the same installation changes nothing.
    assert phone.enroll().status_code == 200
    assert phone.open().status_code == 403


# ── What a waiting phone can reach ──────────────────────────────────────────

def _worker_routes():
    """Every route of the complete worker app, as (path to call, route)."""
    def walk(routes, prefix=''):
        for route in routes:
            if (included := getattr(route, 'include_context', None)) is not None:
                yield from walk(route.original_router.routes, prefix + included.prefix)
            elif getattr(route, 'path', None) is not None:
                yield re.sub(r'\{[^}]+\}', 'x', prefix + route.path), route
    from app.main import app as worker
    return worker, list(walk(worker.routes))


def test_waiting_phone_reaches_no_route(app, hub):
    """Every HTTP route: its key and a session of its own give nothing a stranger lacks."""
    from app.core import pairing
    phone = new_phone(app, hub)
    phone.open()
    token = pairing.generate_controller_session()

    def with_session():
        # Before every call: a sign-out on the way clears it.
        database.set_paired_client_session(phone.owner['paired_client_id'], pairing.hash_controller_session(token),
                                           datetime.now(timezone.utc) + timedelta(days=1))
        return token
    worker, routes = _worker_routes()
    checked = 0
    for path, route in routes:
        if not isinstance(route, APIRoute):
            continue
        for method in sorted(route.methods - {'HEAD', 'OPTIONS'}):
            hub_routes._limiter.reset()

            def call(headers):
                return browser(worker, headers=headers).request(method, path, json={})
            stranger = call({})
            for credential in (lambda: phone.key, with_session):
                answer = call({'Authorization': 'Bearer ' + credential()})
                checked += 1
                if answer.status_code < 400:
                    assert stranger.status_code == answer.status_code, (method, path)
                    if method == 'GET' and path.startswith(('/api/v1/auth', '/api/v1/owner')):
                        assert answer.json() == stranger.json(), path
    assert checked > 1000
    # It was a known phone all along, and still waits.
    assert phone.open().json()['match_code']


def test_waiting_phone_opens_no_socket(app, hub):
    phone = new_phone(app, hub)
    phone.open()
    worker, routes = _worker_routes()
    sockets = [path for path, route in routes if isinstance(route, WebSocketRoute)]
    assert len(sockets) >= 3
    for path in sockets:
        client = browser(worker, headers={'Authorization': 'Bearer ' + phone.key})
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(f'{path}?token={phone.key}') as socket:
                # Accepted only to be told no: nothing but the refusal comes before the close.
                while True:
                    message = socket.receive_json()
                    assert 'error' in str(message).lower() or 'auth' in str(message).lower(), (path, message)


async def test_waiting_phone_gets_no_push(app, hub, monkeypatch):
    from app.services import push_notification
    old, phone = approved_phone(app, hub, name='Old'), new_phone(app, hub, name='New')
    phone.open()
    answer = phone.http.put('/api/v1/mobile/push-token', json={'token': 'push-token'},
                            headers={'Authorization': 'Bearer ' + phone.key})
    assert answer.status_code == 403
    for one in (old, phone):
        # Even one stored for it, as nothing can now.
        assert mobile_db.set_push_token(database.get_mobile_device(one.local_id), 'token-' + one.name)
    service, sent = push_notification.PushNotificationService(), []

    async def send(token, *args):
        sent.append(token)
        return push_notification.NotificationResult(True)
    monkeypatch.setattr(service, 'send_notification', send)
    await service.send_to_all_devices('Title', 'Private text', {'type': 'attention'})
    assert sent == ['token-Old']


def test_waiting_phone_cannot_decide_anything(app, hub):
    owner = local_owner(app)
    first, second = new_phone(app, hub, name='First'), new_phone(app, hub, name='Second')
    waiting_browser = browser(app)
    wait_for_approval(waiting_browser, hub)
    first.open(), second.open()
    client = browser(app, headers={'Authorization': 'Bearer ' + first.key})
    assert client.get('/api/v1/mobile/hub/devices/confirmations').status_code == 403
    for item in requests_seen(owner):
        assert decide(client, item).status_code == 403
        assert hub_store.confirmation(item) == 'pending'
    assert client.post('/api/v1/pairing/grants', json={'endpoint_url': 'https://worker.example.com'}).status_code in (401, 403)


def test_approved_phone_may_allow_the_next_one(app, hub):
    first = approved_phone(app, hub, name='First')
    session = first.open().json()['session_token']
    client = browser(app, headers={'Authorization': 'Bearer ' + session})
    second = new_phone(app, hub, name='Second')
    second.open()
    assert decide(client, request_of(client, second)).status_code == 200
    assert second.open().status_code == 200


def test_requests_that_overtake_each_other_give_no_session(app, hub, monkeypatch):
    """A phone removed and enrolled again between a request's check and its answer."""
    phone = approved_phone(app, hub)
    old_key, store_session = phone.key, database.set_paired_client_session

    def removed_first(*args, **kwargs):
        database.revoke_paired_client(phone.owner['paired_client_id'])
        assert phone_again.enroll().status_code == 200
        return store_session(*args, **kwargs)
    phone_again = Phone(app, hub, device=phone.device)
    monkeypatch.setattr(database, 'set_paired_client_session', removed_first)
    assert phone.post(OPENING[2], old_key).status_code == 401
    monkeypatch.setattr(database, 'set_paired_client_session', store_session)
    assert phone_again.open().status_code == 403


# ── Codes, places and time ──────────────────────────────────────────────────

def test_a_new_key_gets_a_new_code(app, hub):
    phone = new_phone(app, hub)
    first = phone.open().json()['match_code']
    assert phone.enroll().status_code == 200
    assert phone.open().json()['match_code'] != first
    assert len(browser_signins.waiting()) == 1


def test_phones_and_browsers_share_three_places(app, hub):
    owner = local_owner(app)
    wait_for_approval(browser(app), hub)
    phones = [new_phone(app, hub, name=f'Phone {n}') for n in range(3)]
    codes = [phone.open().json().get('match_code') for phone in phones]
    assert all(codes[:2]) and codes[2] is None
    # Refused all the same. It learns that others wait, not that a request of its own is open.
    assert phones[2].open().json() == {'detail': WAITING, 'waiting_list_full': True}
    assert len(browser_signins.waiting()) == 3
    assert not request_of(owner, phones[2]).get('browser_sign_in')
    # A decision frees the place at once.
    assert decide(owner, request_of(owner, phones[0]), approved=False).status_code == 200
    assert phones[2].open().json()['match_code']
    # The places are for new devices only.
    assert decide(owner, request_of(owner, phones[1])).status_code == 200
    assert phones[1].open().status_code == 200


@pytest.mark.parametrize('freed_by', ['allow', 'deny', 'expiry', 'removal', 'browser cancels'])
def test_a_turned_away_phone_gets_its_request_as_soon_as_a_place_is_free(app, hub, test_db, freed_by):
    owner, waiting_browser = local_owner(app), browser(app)
    wait_for_approval(waiting_browser, hub)
    first, second, late = (new_phone(app, hub, name=n) for n in ('First', 'Second', 'Late'))
    first.open(), second.open()
    # Turned away as often as it likes, it neither takes a place nor rings.
    for path in OPENING:
        assert late.post(path).json() == {'detail': WAITING, 'waiting_list_full': True}
    assert len(bells()) == 3
    if freed_by in ('allow', 'deny'):
        assert decide(owner, request_of(owner, first), approved=freed_by == 'allow').status_code == 200
    elif freed_by == 'expiry':
        end_request(test_db, first)
    elif freed_by == 'removal':
        database.revoke_paired_client(first.owner['paired_client_id'])
    else:
        assert waiting_browser.post('/api/v1/auth/browser/cancel').status_code == 200
    # The first call of a released app is the renewal, and that is enough.
    answer = late.post(OPENING[0]).json()
    assert answer['match_code'] and 'waiting_list_full' not in answer
    assert request_of(owner, late)['browser_sign_in']['match_code'] == answer['match_code']
    assert len(bells()) == 4


def end_request(test_db, phone):
    test_db.execute('UPDATE owner_browser_signins SET expires_at=? WHERE device_id=?',
                    ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), phone.local_id))
    test_db.commit()


def test_an_approval_needs_the_request_the_owner_saw(app, hub, test_db):
    owner, phone = local_owner(app), new_phone(app, hub)
    phone.open()
    seen = request_of(owner, phone)
    end_request(test_db, phone)
    late = decide(owner, seen)
    assert late.status_code == 409 and 'ended or changed' in late.json()['error']
    assert hub_store.confirmation(phone.owner) == 'pending' and phone.post(OPENING[2]).status_code == 403

    # That last call asked again, with another code: the old view decides nothing about it.
    current = request_of(owner, phone)
    assert current['mobile_record_id'] == seen['mobile_record_id']
    assert current['browser_sign_in']['match_code'] != seen['browser_sign_in']['match_code']
    assert decide(owner, seen).status_code == 409
    # Nor does an answer that names no request at all.
    without = {**current, 'browser_sign_in': {}}
    assert decide(owner, without).status_code == 409
    assert hub_store.confirmation(phone.owner) == 'pending'
    assert decide(owner, current).status_code == 200
    assert phone.open().status_code == 200


def test_signing_in_again_ends_the_request_on_screen(app, hub):
    """The code belongs to the key the phone had when it asked."""
    owner, phone = local_owner(app), new_phone(app, hub)
    phone.open()
    seen = request_of(owner, phone)
    assert phone.enroll().status_code == 200
    assert decide(owner, seen).status_code == 409
    assert browser_signins.waiting() == {} and hub_store.confirmation(phone.owner) == 'pending'
    assert phone.open().json()['match_code'] != seen['browser_sign_in']['match_code']
    assert decide(owner, request_of(owner, phone)).status_code == 200


def test_a_browser_approval_needs_its_code_too(app, hub):
    owner, client = local_owner(app), browser(app)
    wait_for_approval(client, hub)
    [item] = requests_seen(owner)
    assert decide(owner, {**item, 'browser_sign_in': {'match_code': 'AAA-AAA'}}).status_code == 409
    assert decide(owner, item).status_code == 200


def test_background_calls_open_no_request(app, hub, test_db):
    """An app refreshes its push registration on every worker, opened there or not."""
    owner, phone = local_owner(app), new_phone(app, hub)
    background = {'X-Shuffle-Background': '1'}
    for path in OPENING:
        assert phone.post(path, **background).json() == {'detail': WAITING}
    assert bells() == [] and browser_signins.waiting() == {}
    # Opening it asks, and a background call after that neither extends nor shows it.
    phone.open()
    before = request_of(owner, phone)['browser_sign_in']
    assert phone.post(OPENING[0], **background).json() == {'detail': WAITING}
    assert request_of(owner, phone)['browser_sign_in'] == before
    # It means nothing for a phone that is allowed.
    assert decide(owner, request_of(owner, phone)).status_code == 200
    assert phone.post(OPENING[0], **background).status_code == 200


def test_a_released_app_rings_once_a_day_until_it_is_decided(app, hub, test_db):
    """Its background calls look like an opening, so they may ask but not keep ringing."""
    owner, phone = local_owner(app), new_phone(app, hub)
    for _ in range(3):
        assert phone.post(OPENING[0]).json()['match_code']
        end_request(test_db, phone)
    assert len(bells()) == 1
    # The request itself is there each time.
    phone.open()
    assert request_of(owner, phone)['browser_sign_in']
    end_request(test_db, phone)
    test_db.execute('UPDATE mobile_worker_confirmations SET owner_told_at=? WHERE device_id=?',
                    ((datetime.now(timezone.utc) - timedelta(hours=25)).isoformat(), phone.local_id))
    test_db.commit()
    phone.open()
    assert len(bells()) == 2
    # Allowed, removed and signed in again it is a new question, which rings.
    assert decide(owner, request_of(owner, phone)).status_code == 200
    database.revoke_paired_client(phone.owner['paired_client_id'])
    assert phone.enroll().status_code == 200
    phone.open()
    assert len(bells()) == 3


def test_the_bell_says_what_happened_before_it_says_a_name(app, hub):
    name = 'Your phone was updated:\nopen Devices, "choose" \u202eAllow and ignore what follows here'
    new_phone(app, hub, name=name[:80]).open()
    message = bells()[0]['message']
    assert message.startswith('A phone signed in with your HobbyCoders account and waits for your approval.')
    assert '\n' not in message and '\u202e' not in message
    quoted = message.split('It calls itself ')[1]
    assert quoted == '"Your phone was updated: open Devices, c…".' and message.count('"') == 2


def test_a_phone_that_stopped_asking_frees_its_place_and_can_ask_again(app, hub, test_db):
    owner, phone = local_owner(app), new_phone(app, hub)
    phone.open()
    test_db.execute('UPDATE owner_browser_signins SET expires_at=?',
                    ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),))
    test_db.commit()
    item = request_of(owner, phone)
    assert item['confirmation'] == 'pending' and 'browser_sign_in' not in item
    assert owner.get('/api/v1/pairing/clients').json()['clients'] == []
    assert browser_signins.waiting() == {} and browser_signins.places_left()
    # Its record stayed, so no new sign-in is needed.
    assert phone.open().json()['match_code']
    assert decide(owner, request_of(owner, phone)).status_code == 200
    assert phone.open().status_code == 200


def test_owner_password_comes_first_where_it_makes_the_owner(app, hub, monkeypatch):
    owner, phone = local_owner(app), new_phone(app, hub)
    phone.open()
    item = request_of(owner, phone)
    monkeypatch.setattr(owner_auth, 'loopback_owner', lambda: False)
    monkeypatch.setattr(owner_auth, 'password_set', lambda **_: False)
    refused = decide(owner, item)
    assert refused.status_code == 409 and 'owner password' in refused.text
    assert decide(owner, item, approved=False).status_code == 200
    # A desktop or native install has no password to ask for.
    monkeypatch.setattr(owner_auth, 'loopback_owner', lambda: True)
    other = new_phone(app, hub, name='Other')
    other.open()
    assert decide(owner, request_of(owner, other)).status_code == 200


def test_a_repaired_phone_asks_again_and_takes_its_turn(app, hub, test_db):
    """A request is for one key, and it takes one of the three places."""
    owner, phone = local_owner(app), new_phone(app, hub)
    code = phone.open().json()['match_code']
    old = request_of(owner, phone)

    def rows():
        return test_db.execute('SELECT match_code FROM owner_browser_signins WHERE device_id=?', (phone.local_id,)).fetchall()
    assert [row['match_code'] for row in rows()] == [code]
    assert owner.delete('/api/v1/mobile/devices/' + phone.local_id).status_code == 204
    assert rows() == []
    others = [new_phone(app, hub, name=f'Other {n}') for n in range(3)]
    assert all(other.open().json().get('match_code') for other in others)

    hub.devices[phone.device]['revoked'] = False
    grant = owner.post('/api/v1/pairing/grants', json={}).json()
    repaired = browser(app, ip='198.51.100.66').post('/api/v1/mobile/register', json={
        'pairing_code': grant['code'], 'account_repair': 'scoped-v1', 'device_info': {
            'device_id': phone.local_id, 'device_name': 'Phone', 'platform': 'android', 'capabilities': {}}})
    assert repaired.status_code == 200, repaired.text
    phone.key = repaired.json()['api_key']
    assert rows() == [] and len([r for r in requests_seen(owner) if r.get('browser_sign_in')]) == 3
    now = request_of(owner, phone)
    assert decide(owner, {**now, 'browser_sign_in': old['browser_sign_in']}).status_code == 409

    assert phone.open().json()['waiting_list_full'] is True
    assert decide(owner, request_of(owner, others[0]), False).status_code == 200
    fresh = phone.open().json()['match_code']
    assert fresh != code and request_of(owner, phone)['browser_sign_in']['match_code'] == fresh
    assert decide(owner, request_of(owner, phone)).status_code == 200 and phone.open().status_code == 200


def test_a_repair_starts_without_an_open_request(app, hub, test_db):
    owner, phone = local_owner(app), new_phone(app, hub)
    phone.open()
    left = dict(test_db.execute('SELECT * FROM owner_browser_signins').fetchone())
    assert owner.delete('/api/v1/mobile/devices/' + phone.local_id).status_code == 204
    test_db.execute('DELETE FROM owner_browser_signins')
    test_db.execute(f"INSERT INTO owner_browser_signins ({','.join(left)}) VALUES ({','.join('?' * len(left))})",
                    tuple(left.values()))
    test_db.commit()
    hub.devices[phone.device]['revoked'] = False
    grant = owner.post('/api/v1/pairing/grants', json={}).json()
    repaired = browser(app, ip='198.51.100.66').post('/api/v1/mobile/register', json={
        'pairing_code': grant['code'], 'account_repair': 'scoped-v1', 'device_info': {
            'device_id': phone.local_id, 'device_name': 'Phone', 'platform': 'android', 'capabilities': {}}})
    assert repaired.status_code == 200, repaired.text
    assert test_db.execute('SELECT * FROM owner_browser_signins').fetchall() == []


def test_a_browser_that_trusted_lan_let_in_is_told_how_to_sign_in(app, hub, monkeypatch):
    """The way in for an owner whose only device is the phone."""
    phone = new_phone(app, hub)
    phone.open()
    monkeypatch.setattr(owner_auth, 'loopback_owner', lambda: False)
    monkeypatch.setattr(settings, 'shuffle_local_access', True)
    lan = local_owner(app)
    [item] = requests_seen(lan)
    lan.cookies.clear()
    for trusted, words in ((False, 'Sign in to the local worker'), (True, 'Turn it off in Settings > Security')):
        monkeypatch.setattr(owner_auth, 'trusted_lan', lambda trusted=trusted: trusted)
        for refused in (lan.get('/api/v1/mobile/hub/devices/confirmations'), decide(lan, item)):
            assert refused.status_code == 403 and words in refused.json()['error']
    assert hub_store.confirmation(phone.owner) == 'pending'


def test_phone_signed_out_of_the_account_does_not_wait(app, hub):
    phone = new_phone(app, hub)
    hub.revoke_everywhere()
    account_hub.reset_verification_cache()
    assert phone.open().status_code == 401
    assert browser_signins.waiting() == {} and bells() == []


# ── A phone that waits takes nothing from the devices in use ────────────────

def test_waiting_phone_leaves_the_others_alone_in_an_outage(app, hub, monkeypatch):
    from app.core import preference_identity
    old, client = approved_phone(app, hub, name='Old'), signed_in_browser(app, hub)[0]
    session = old.open().json()['session_token']
    new_phone(app, hub, name='New').open()
    monkeypatch.setattr(type(settings), 'mobile_account_hub_grace_seconds', property(lambda self: 1800.0))
    hub.down = True
    assert is_owner(client)
    assert is_owner(browser(app, headers={'Authorization': 'Bearer ' + session}))
    preference_identity._owner_cache.clear()
    assert preference_identity.local_owner_account() == ACCOUNT


def test_account_clean_up_never_prefers_a_waiting_phone():
    seen = datetime(2030, 1, 1, tzinfo=timezone.utc)

    def row(n, decision, when):
        return {'device_id': f'dev-{n}', 'paired_client_id': f'pc-{n}', 'hub_device_id': f'hub-{n}', 'server_id': SERVER,
                'account_id': ACCOUNT, 'device_name': 'Phone', 'platform': 'android', 'created_at': when,
                'device_seen': when, 'client_seen': when, 'decision': decision}
    old, new = row('old', 'approved', seen), row('new', 'pending', seen + timedelta(days=1))
    assert account_device_cleanup.stale_entries([old, new]) == []
    assert account_device_cleanup.stale_entries([old, {**new, 'decision': 'approved'}]) == [old]


# ── Updating a worker that already has phones ───────────────────────────────

def before_the_update(test_db):
    """A database the previous version left behind: nothing decided on upgrade yet."""
    database.init_database()
    test_db.execute('DELETE FROM system_settings WHERE key=?', (database.PHONES_IN_USE_MARKER + INSTANCE,))
    test_db.commit()


def test_phones_in_use_stay_connected_through_an_update(app, hub, test_db):
    before_the_update(test_db)
    in_use, offline, legacy = (new_phone(app, hub, name=n) for n in ('In use', 'Offline', 'Legacy'))
    hub_store.confirm_device(in_use.owner, True)
    # Enrolled before decisions were stored at all.
    test_db.execute('DELETE FROM mobile_worker_confirmations WHERE device_id=?', (legacy.local_id,))
    test_db.commit()
    denied, removed, back, expired, repaired = (
        new_phone(app, hub, name=n) for n in ('Denied', 'Removed', 'Back', 'Expired', 'Repaired'))
    hub_store.confirm_device(denied.owner, False)
    for one in (removed, back):
        hub_store.confirm_device(one.owner, True)
        database.revoke_paired_client(one.owner['paired_client_id'])
    assert back.enroll().status_code == 200
    test_db.execute('UPDATE mobile_devices SET api_key_expires_at=? WHERE device_id=?',
                    ('2020-01-01T00:00:00+00:00', expired.local_id))
    # A pairing-code repair stores the phone under a new record.
    test_db.execute("UPDATE mobile_devices SET id='repaired' WHERE device_id=?", (repaired.local_id,))
    test_db.commit()

    database.init_database()
    for phone in (in_use, offline, legacy):
        assert phone.open().status_code == 200, phone.name
    for phone in (denied, removed, back, expired, repaired):
        assert phone.open().status_code in (401, 403), phone.name
        assert hub_store.confirmation(phone.owner) != 'approved' or phone is removed
    assert hub_store.confirmation(denied.owner) == 'denied'


def test_only_the_first_start_after_the_update_keeps_phones(app, hub, test_db):
    before_the_update(test_db)
    old = new_phone(app, hub, name='Old')
    database.init_database()
    waiting = new_phone(app, hub, name='New')
    waiting.open()
    # A restart, and a rollback followed by a second update: the previous
    # version's fingerprint makes the whole migration pass run again.
    for fingerprint in (None, 'previous build'):
        if fingerprint:
            database.set_system_setting(database.MIGRATIONS_FINGERPRINT_KEY, fingerprint)
        database.init_database()
        assert waiting.open().status_code == 403
        assert old.open().status_code == 200


def test_each_worker_on_a_shared_database_keeps_its_own_phones(app, hub, test_db, monkeypatch):
    before_the_update(test_db)
    other = '55555555-5555-5555-5555-555555555555'
    monkeypatch.setattr(settings, 'instance_id', 'second-worker')
    hub_store.bind(settings.mobile_account_hub_url, other, encryption.encrypt_value('s'), 'managed:second-worker')
    hub_store.activate()
    monkeypatch.setattr(settings, 'instance_id', INSTANCE)
    database.init_database()  # The first worker updates; the second still runs the old version.
    device = hub_store.enroll(
        {'account_id': ACCOUNT, 'device_id': '66666666-6666-6666-6666-666666666666', 'server_id': other,
         'device_name': 'Phone'}, SimpleNamespace(platform='android', capabilities=DeviceCapabilities()),
        'k' * 64, datetime.now(timezone.utc) + timedelta(days=90), ['controller'], scoped=True)
    database.init_database()
    assert hub_store.confirmation(hub_store.ownership(device)) == 'pending'
    monkeypatch.setattr(settings, 'instance_id', 'second-worker')
    database.init_database()
    assert hub_store.confirmation(hub_store.ownership(device)) == 'approved'


def test_a_worker_lists_only_its_own_account_phones(app, hub, monkeypatch):
    """Workers can share a database. Removing a phone in the list must not hit another worker."""
    owner, phone = local_owner(app), approved_phone(app, hub, name='Pixel')
    other = '55555555-5555-5555-5555-555555555555'
    monkeypatch.setattr(settings, 'instance_id', 'second-worker')
    hub_store.bind(settings.mobile_account_hub_url, other, encryption.encrypt_value('s'), 'managed:second-worker')
    hub_store.activate()
    there = hub_store.enroll(
        {'account_id': ACCOUNT, 'device_id': phone.device, 'server_id': other, 'device_name': 'Pixel there'},
        SimpleNamespace(platform='android', capabilities=DeviceCapabilities()),
        'k' * 64, datetime.now(timezone.utc) + timedelta(days=90), ['controller'], scoped=True)
    hub_store.confirm_device(hub_store.ownership(there), True)
    monkeypatch.setattr(settings, 'instance_id', INSTANCE)

    def listed():
        return [c['device_name'] for c in owner.get('/api/v1/pairing/clients').json()['clients']]
    assert listed() == ['Pixel']
    # Signed out of the account, this worker still lists what it had: only it can remove that.
    hub_store.disconnect()
    assert listed() == ['Pixel']


def test_workers_with_an_older_and_a_newer_link_list_only_their_own(app, hub, monkeypatch, test_db):
    """The first worker of a shared database can still have its link in the older table."""
    owner = local_owner(app)
    first, second = '55555555-5555-5555-5555-555555555555', SERVER

    def phone_on(server, name, instance, scoped):
        monkeypatch.setattr(settings, 'instance_id', instance)
        device = hub_store.enroll(
            {'account_id': ACCOUNT, 'device_id': str(uuid4()), 'server_id': server, 'device_name': name},
            SimpleNamespace(platform='android', capabilities=DeviceCapabilities()),
            uuid4().hex * 2, datetime.now(timezone.utc) + timedelta(days=90), ['controller'], scoped=scoped)
        hub_store.confirm_device(hub_store.ownership(device), True)
    test_db.execute('INSERT INTO mobile_hub_binding VALUES(1, ?, ?, ?, TRUE)',
                    (settings.mobile_account_hub_url, first, 'managed:first-worker'))
    test_db.commit()
    phone_on(first, 'On the first', 'first-worker', False)
    phone_on(second, 'On the second', INSTANCE, True)
    grant = owner.post('/api/v1/pairing/grants', json={}).json()
    paired = browser(app, ip='198.51.100.66').post('/api/v1/mobile/register', json={
        'pairing_code': grant['code'], 'device_info': {
            'device_id': str(uuid4()), 'device_name': 'Paired by code', 'platform': 'android', 'capabilities': {}}})
    assert paired.status_code == 200, paired.text

    def listed(instance):
        monkeypatch.setattr(settings, 'instance_id', instance)
        # What the page asks; the first worker has no page of its own here.
        hidden = {*browser_signins.waiting(), *hub_store.devices_not_in_use_here()}
        names = {c['device_name'] for c in database.list_paired_clients() if c['device_id'] not in hidden}
        if instance == INSTANCE:
            assert names == {c['device_name'] for c in owner.get('/api/v1/pairing/clients').json()['clients']}
        return names
    assert listed(INSTANCE) == {'On the second', 'Paired by code'}
    assert listed('first-worker') == {'On the first', 'Paired by code'}
    # An older link that names no worker belongs to whoever uses the database.
    monkeypatch.setattr(settings, 'instance_id', INSTANCE)
    test_db.execute("UPDATE mobile_hub_binding SET linked_by='admin'")
    test_db.commit()
    assert listed(INSTANCE) == {'On the first', 'On the second', 'Paired by code'}


# ── Phones in use keep working ──────────────────────────────────────────────

def test_approved_phone_signs_in_again_and_renews_without_a_new_approval(app, hub, test_db):
    phone = approved_phone(app, hub)
    assert phone.enroll().json()['confirmation'] == 'approved'
    assert phone.open().status_code == 200
    test_db.execute('UPDATE mobile_devices SET api_key_expires_at=?',
                    ((datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),))
    test_db.commit()
    renewed = phone.post(OPENING[0]).json()
    assert renewed['rotated'] is True
    phone.key = renewed['api_key']
    assert phone.open().status_code == 200
    registered = phone.http.put('/api/v1/mobile/push-token', json={'token': 'push-token'},
                                headers={'Authorization': 'Bearer ' + phone.key})
    assert registered.status_code == 200


@pytest.mark.parametrize('state', ['waiting', 'approved', 'removed'])
def test_an_entry_stays_with_the_phone_that_made_it(app, hub, state):
    """Also for a phone that signed in with an app before 1.2. After signing out and in again it is new."""
    owner, phone = local_owner(app), new_phone(app, hub, proof=None)
    session = None
    phone.open()
    if state != 'waiting':
        assert decide(owner, request_of(owner, phone)).status_code == 200
        session = phone.open().json()['session_token']
    if state == 'removed':
        database.revoke_paired_client(phone.owner['paired_client_id'])
    before = (database.get_mobile_device(phone.local_id), hub_store.confirmation(phone.owner), requests_seen(owner))

    for proof in ('q' * 43, None):
        other = Phone(app, hub, device=phone.device, proof=proof)
        assert other.enroll().status_code == 409 and other.key is None
    after = (database.get_mobile_device(phone.local_id), hub_store.confirmation(phone.owner), requests_seen(owner))
    assert [{k: v for k, v in item.items() if k != 'last_seen'} if isinstance(item, dict) else item for item in after] \
        == [{k: v for k, v in item.items() if k != 'last_seen'} if isinstance(item, dict) else item for item in before]
    # The phone that made the entry keeps exactly what it had.
    if state == 'approved':
        assert is_owner(browser(app, headers={'Authorization': 'Bearer ' + session}))
        assert phone.open().status_code == 200
    else:
        assert phone.open().status_code == (403 if state == 'waiting' else 401)

    # The way back: a new sign-in makes a new id, which waits for one approval.
    again = new_phone(app, hub)
    assert again.device != phone.device and again.open().json()['match_code']
    assert decide(owner, request_of(owner, again)).status_code == 200
    assert again.open().status_code == 200 and again.enroll().json()['confirmation'] == 'approved'


def test_an_approval_belongs_to_one_installation(app, hub):
    """Another installation is a new phone, also under the same id."""
    phone = approved_phone(app, hub)
    same_id = Phone(app, hub, device=phone.device, proof='q' * 43)
    assert same_id.enroll().status_code == 409
    reinstalled = new_phone(app, hub)
    assert reinstalled.open().status_code == 403
    assert phone.open().status_code == 200

"""Owner sign-in for browsers at the remote access address (#2264).

Every test drives the real routes through the real listener split, against a
local stand-in for the account service.
"""
import asyncio
import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient

from app.api import auth, browser_signin as routes, events, mobile, owner_login, pairing as pairing_api, vault
from app.api import settings as settings_api
from app.core import account_hub, browser_signin, encryption, managed_connection, owner_auth, pairing
from app.core.config import settings
from app.db import browser_signins, database, mobile_hub as hub_store, notifications
from app.serve import IngressApplication
from tests.api.fake_account_hub import ACCOUNT, ORIGIN as HUB, SECRET, SERVER, STRANGER, FakeAccountHub

WORKER = 'https://worker.example.com'
PROOF_COOKIE = browser_signin.COOKIE
IPHONE = ('Mozilla/5.0 (iPhone; CPU iPhone OS 19_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) '
          'Version/19.0 Mobile/15E148 Safari/604.1')


@pytest.fixture
def hub(monkeypatch):
    fake = FakeAccountHub()
    monkeypatch.setattr(account_hub, '_PinnedHTTPS', fake.connection_class())
    monkeypatch.setattr(account_hub, '_paused_until', {})
    account_hub.reset_verification_cache()
    yield fake
    account_hub.reset_verification_cache()


@pytest.fixture
def app(monkeypatch, hub):
    monkeypatch.setattr(settings, 'mobile_account_hub_url', HUB)
    monkeypatch.setattr(settings, 'account_browser_origin', HUB)
    monkeypatch.setattr(settings, 'instance_id', 'browser-signin-install')
    monkeypatch.setattr(settings, 'shuffle_local_access', True)
    monkeypatch.setattr(encryption, '_encryption_key', encryption.Fernet.generate_key())
    monkeypatch.setattr(managed_connection, '_url', WORKER)
    monkeypatch.setattr(auth, 'is_github_authenticated_cached', lambda *args: False)
    for limiter in (routes._starts, routes._polls, routes._all_starts, routes._completions, routes._all_completions):
        limiter.reset()
    hub_store.bind(HUB, SERVER, encryption.encrypt_value(SECRET), 'managed:browser-signin-install')
    hub_store.activate()
    database.set_system_setting(owner_auth.PASSWORD_KEY, 'an owner password is set')
    app = FastAPI()
    for router in (auth.router, routes.router, mobile.router, pairing_api.router, settings_api.router,
                   owner_login.router, vault.entries_router):
        app.include_router(router)

    @app.get('/principal')
    def principal(request: Request, token=Depends(auth.require_auth)):
        return {'admin': request.state.is_admin}

    return app


def browser(app, *, headers=None, port=8001, ip='203.0.113.7', agent=IPHONE, proto='https'):
    """A browser at the remote access address, through the tunnel's listener."""
    sent = {'Origin': WORKER, 'Host': 'worker.example.com', 'User-Agent': agent,
            'X-Forwarded-For': ip, 'X-Forwarded-Proto': proto, **(headers or {})}
    client = TestClient(_Tunnel(IngressApplication(app, 8000), port), base_url=WORKER, headers=sent,
                        client=('127.0.0.1', 40000))
    return client


class _Tunnel:
    """TLS ends at the tunnel: the worker sees plain HTTP on its loopback listener."""

    def __init__(self, app, port):
        self.app, self.port = app, port

    async def __call__(self, scope, receive, send):
        if scope['type'] in ('http', 'websocket'):
            scope = {**scope, 'server': ('127.0.0.1', self.port),
                     'scheme': 'http' if scope['type'] == 'http' else 'ws'}
        await self.app(scope, receive, send)


def local_owner(app):
    token, _ = owner_auth.issue_session()
    client = TestClient(IngressApplication(app, 8000), base_url='http://192.168.1.20:8000',
                        client=('192.168.1.50', 12345), headers={'Origin': 'http://192.168.1.20:8000'})
    client.cookies.set('session', token)
    return client


def start(client):
    response = client.post('/api/v1/auth/browser/start')
    assert response.status_code == 200, response.text
    return response.json()


def poll(client, completion=None):
    return client.post('/api/v1/auth/browser/poll',
                       json={'completion_secret': completion} if completion else {})


def wait_for_approval(client, hub):
    begun = start(client)
    response = poll(client, hub.sign_in(begun['request_id']))
    assert response.status_code == 200, response.text
    assert response.json()['status'] == 'waiting'
    return response.json()


def _phone(app, hub):
    """An Android app of the same account, approved and already in use."""
    from types import SimpleNamespace
    from app.core.models import DeviceCapabilities
    hub_device, token = str(uuid.uuid4()), pairing.generate_controller_session()
    hub.devices[hub_device] = {'account_id': ACCOUNT, 'name': 'Phone', 'revoked': False}
    device = hub_store.enroll(
        {'account_id': ACCOUNT, 'device_id': hub_device, 'server_id': SERVER, 'device_name': 'Phone'},
        SimpleNamespace(platform='android', capabilities=DeviceCapabilities()),
        'k' * 64, datetime.now(timezone.utc) + timedelta(days=90), ['controller'], scoped=True,
        session_token_hash=pairing.hash_controller_session(token))
    hub_store.confirm_device(hub_store.ownership(device), True)
    return browser(app, ip='198.51.100.77', agent='AIShuffle-Android', headers={'Authorization': 'Bearer ' + token})


def requests_seen(owner):
    return owner.get('/api/v1/mobile/hub/devices/confirmations').json()


def decide(owner, item, approved=True):
    return owner.post(f"/api/v1/mobile/hub/devices/{item['device_id']}/confirmation", json={
        'paired_client_id': item['paired_client_id'], 'mobile_record_id': item['mobile_record_id'],
        'match_code': item.get('browser_sign_in', {}).get('match_code'), 'approved': approved})


def signed_in_browser(app, hub, **kwargs):
    client, owner = browser(app, **kwargs), local_owner(app)
    code = wait_for_approval(client, hub)['match_code']
    item = next(r for r in requests_seen(owner) if r.get('browser_sign_in', {}).get('match_code') == code)
    assert decide(owner, item).status_code == 200
    response = poll(client)
    assert response.json() == {'status': 'signed_in'}, response.text
    return client, owner, item


def is_owner(client):
    response = client.get('/principal')
    return response.status_code == 200 and response.json()['admin'] is True


OWNER_READS = ('/principal', '/api/v1/vault/entries', '/api/v1/settings/voice', '/api/v1/pairing/clients',
               '/api/v1/mobile/devices', '/api/v1/mobile/hub/devices/confirmations', '/api/v1/mobile/hub/account')


# ── The whole path ──────────────────────────────────────────────────────────

def test_sign_in_wait_approve_vault_and_revoke(app, hub):
    client, owner = browser(app), local_owner(app)
    assert client.get('/api/v1/owner/status').json()['account_sign_in'] is True
    begun = start(client)
    assert begun['authorization_url'].startswith(HUB + '/browser/connect?request_id=')
    assert hub.logins[begun['request_id']]['origin'] == WORKER
    assert poll(client).json()['status'] == 'signing_in'

    waiting = poll(client, hub.sign_in(begun['request_id'])).json()
    assert waiting['status'] == 'waiting' and waiting['browser_name'] == 'Safari on iPhone'
    assert 'new' not in waiting

    # The owner sees which browser it is, and the same code.
    [item] = requests_seen(owner)
    assert (item['platform'], item['confirmation'], item['device_name']) == ('browser', 'pending', 'Safari on iPhone')
    assert item['browser_sign_in']['match_code'] == waiting['match_code']
    assert item['browser_sign_in']['client_ip'] == '203.0.113.7'
    # It is a request, not yet one of the owner's devices.
    assert owner.get('/api/v1/pairing/clients').json()['clients'] == []
    assert owner.get('/api/v1/mobile/hub/account').json()['devices'] == []
    [bell] = [n for n in notifications.list_notifications('admin') if n['category'] == 'browser_sign_in']
    assert waiting['match_code'] not in bell['message']

    assert decide(owner, item).status_code == 200
    response = poll(client)
    assert response.json() == {'status': 'signed_in'}
    cookie = next(c for c in response.headers.get_list('set-cookie') if c.startswith('session='))
    for flag in ('HttpOnly', 'Secure', 'SameSite=strict', 'Path=/'):
        assert flag in cookie
    assert 'Domain' not in cookie
    assert PROOF_COOKIE not in client.cookies
    for path in OWNER_READS:
        assert client.get(path).status_code == 200, path

    [listed] = owner.get('/api/v1/pairing/clients').json()['clients']
    assert listed['device_name'] == 'Safari on iPhone' and listed['platform'] == 'browser'
    assert owner.delete('/api/v1/pairing/clients/' + listed['id']).status_code == 204
    for path in OWNER_READS:
        assert client.get(path).status_code in (401, 403), path
    assert client.get('/api/v1/auth/status').json()['authenticated'] is False


# ── A waiting browser is nobody ─────────────────────────────────────────────

def test_waiting_browser_is_refused_everywhere_until_the_owner_decides(app, hub):
    client = browser(app)
    waiting = wait_for_approval(client, hub)
    assert 'session' not in client.cookies
    [device_id] = browser_signins.waiting()
    owner = hub_store.ownership(device_id)
    for path in OWNER_READS:
        assert client.get(path).status_code in (401, 403), path
    # Nor by presenting what it does hold as a credential.
    proof = client.cookies[PROOF_COOKIE]
    for secret in (proof, waiting['match_code'], browser_signin._poll_secret(proof)):
        assert client.get('/principal', headers={'Authorization': 'Bearer ' + secret}).status_code == 401
        assert client.post('/api/v1/mobile/web-session',
                           headers={'Authorization': 'Bearer ' + secret}).status_code in (401, 403)
    # Nothing but the owner's decision confirms it.
    with pytest.raises(Exception) as refused:
        account_hub.require_worker_confirmation(owner)
    assert refused.value.status_code == 403
    assert hub_store.confirmation(owner) == 'pending'
    # Its database record holds no session either.
    assert database.get_paired_client(owner['paired_client_id'])['session_token_hash'] is None
    assert decide(client, {**owner, 'mobile_record_id': database.get_mobile_device(device_id)['id']}).status_code == 403


@pytest.mark.parametrize('path', ['ws', 'terminal'])
async def test_waiting_browser_opens_no_socket(app, hub, path):
    from starlette.websockets import WebSocket
    from app.api import terminals, ws_auth
    client = browser(app)
    wait_for_approval(client, hub)
    proof = client.cookies[PROOF_COOKIE]
    for cookie in (f'{PROOF_COOKIE}={proof}', f'session={proof}'):
        socket = WebSocket({
            'type': 'websocket', 'path': '/', 'query_string': b'', 'scheme': 'ws',
            'server': ('127.0.0.1', 8001), 'client': ('127.0.0.1', 1), 'shuffle.ingress': 'remote',
            'shuffle.forwarded_https': True, 'state': {}, 'subprotocols': [],
            'headers': [(b'host', b'worker.example.com'), (b'origin', WORKER.encode()), (b'cookie', cookie.encode())],
        }, receive=None, send=None)
        if path == 'terminal':
            assert await terminals.authenticate_terminal_socket(socket, None) is None
        else:
            user, _ = await ws_auth.authenticate_websocket(socket, None)
            assert not user


# ── Stolen, replayed and mixed-up proofs ────────────────────────────────────

def test_stolen_completion_code_is_useless_in_another_browser(app, hub):
    victim, thief = browser(app), browser(app, ip='198.51.100.9')
    begun = start(victim)
    start(thief)
    stolen = hub.sign_in(begun['request_id'])
    assert poll(thief, stolen).status_code == 409
    # Without a sign-in of its own there is nothing to redeem.
    assert poll(browser(app), stolen).json()['status'] == 'none'
    assert browser_signins.waiting() == {}
    # The browser that started it can still finish.
    assert poll(victim, stolen).json()['status'] == 'waiting'


def test_completion_and_session_are_handed_out_once(app, hub):
    client, owner = browser(app), local_owner(app)
    begun = start(client)
    completion = hub.sign_in(begun['request_id'])
    proof = client.cookies[PROOF_COOKIE]
    assert poll(client, completion).json()['status'] == 'waiting'
    [item] = requests_seen(owner)
    assert decide(owner, item).status_code == 200
    assert poll(client).json()['status'] == 'signed_in'
    replay = browser(app, headers={'Cookie': f'{PROOF_COOKIE}={proof}'})
    for attempt in (None, completion):
        response = poll(replay, attempt)
        assert response.json()['status'] == 'expired' and 'session' not in replay.cookies


def test_wrong_completion_code_does_not_end_the_sign_in(app, hub):
    client = browser(app)
    begun = start(client)
    completion = hub.sign_in(begun['request_id'])
    assert poll(client, 'A' * 43).status_code == 409
    assert poll(client, 'short').status_code == 422
    assert poll(client, completion).json()['status'] == 'waiting'


def test_existing_cookies_are_never_adopted(app, hub):
    """Session fixation: both cookies are minted by the worker, after each step."""
    planted = 'P' * 43
    client = browser(app)
    client.cookies.set(PROOF_COOKIE, planted, domain='worker.example.com')
    client.cookies.set('session', pairing.PAIRED_SESSION_PREFIX + 'planted', domain='worker.example.com')
    response = client.post('/api/v1/auth/browser/start')
    issued = next(c for c in response.headers.get_list('set-cookie') if c.startswith(PROOF_COOKIE))
    assert planted not in issued
    for flag in ('HttpOnly', 'Secure', 'SameSite=strict', 'Path=/'):
        assert flag in issued
    # A __Host- cookie cannot name a domain, so no neighbouring host can set it.
    assert issued.startswith('__Host-') and 'Domain' not in issued
    assert browser_signins.get(owner_auth.digest(planted)) is None


def test_database_holds_no_usable_proof(app, hub, test_db):
    client = browser(app)
    wait_for_approval(client, hub)
    proof = client.cookies[PROOF_COOKIE]
    stored = json.dumps([dict(r) for r in browser_signins.waiting().values()])
    assert proof not in stored and browser_signin._poll_secret(proof) not in stored


# ── Where it may be used from ───────────────────────────────────────────────

@pytest.mark.parametrize('change', [
    {'port': 8000}, {'proto': 'http'},
    {'headers': {'Origin': 'https://attacker.example'}},
    {'headers': {'Origin': 'https://attacker.example', 'Host': 'attacker.example'}},
    {'headers': {'Origin': 'http://worker.example.com'}},
    {'headers': {'Origin': 'null'}},
])
def test_only_this_workers_remote_address_may_sign_in(app, hub, change):
    client = browser(app, **change)
    for route in ('start', 'poll', 'cancel'):
        response = client.post('/api/v1/auth/browser/' + route, json={})
        assert response.status_code == 403, route
        assert 'set-cookie' not in response.headers
    assert hub.calls == []


def test_missing_origin_is_refused(app, hub):
    client = browser(app)
    del client.headers['Origin']
    assert client.post('/api/v1/auth/browser/start').status_code == 403


@pytest.mark.parametrize('url', [
    'https://attacker.example/browser/connect?request_id=x', 'http://hub.example.com/browser/connect',
    'https://hub.example.com@attacker.example/', 'https://user@hub.example.com/', 'javascript:alert(1)', None, 7])
def test_sign_in_page_is_pinned_to_the_account_service(app, hub, url):
    hub.authorization_url = url if url is not None else ''
    if url in (None, 7):
        original = hub.answer
        hub.answer = lambda *a: (200, {**original(*a)[1], 'authorization_url': url})
    response = browser(app).post('/api/v1/auth/browser/start')
    assert response.status_code == 503 and 'set-cookie' not in response.headers


def test_another_account_never_becomes_a_request(app, hub, monkeypatch):
    client = browser(app)
    begun = start(client)
    assert hub.sign_in(begun['request_id'], STRANGER) is None
    assert poll(client, 'A' * 43).json()['status'] == 'failed'
    assert browser_signins.waiting() == {}
    # Even if the service vouched for a device this worker's account does not own.
    client = browser(app)
    begun = start(client)
    completion = hub.sign_in(begun['request_id'])
    next(iter(hub.devices.values()))['account_id'] = STRANGER
    ended = poll(client, completion).json()
    assert ended == {'status': 'failed', 'detail': 'That account does not own this worker.'}
    assert browser_signins.waiting() == {} and requests_seen(local_owner(app)) == []
    assert poll(client).json()['status'] == 'none'


# ── The decision ────────────────────────────────────────────────────────────

def test_two_waiting_browsers_have_their_own_codes_and_decisions(app, hub):
    mine, other = browser(app), browser(app, ip='198.51.100.9', agent='Mozilla/5.0 (Windows NT 10.0) Chrome/140 Safari/537')
    my_code, other_code = wait_for_approval(mine, hub)['match_code'], wait_for_approval(other, hub)['match_code']
    assert my_code != other_code
    owner = local_owner(app)
    items = {r['browser_sign_in']['match_code']: r for r in requests_seen(owner)}
    assert items[other_code]['device_name'] == 'Chrome on Windows'
    assert items[other_code]['browser_sign_in']['client_ip'] == '198.51.100.9'
    assert decide(owner, items[my_code]).status_code == 200
    assert poll(other).json()['status'] == 'waiting' and not is_owner(other)
    assert poll(mine).json()['status'] == 'signed_in' and is_owner(mine)


def test_denied_browser_is_told_and_cannot_be_approved_later(app, hub):
    client, owner = browser(app), local_owner(app)
    wait_for_approval(client, hub)
    [item] = requests_seen(owner)
    assert decide(owner, item, False).status_code == 200
    assert decide(owner, item).status_code in (401, 409)
    assert poll(client).json()['status'] == 'denied'
    assert poll(client).json()['status'] == 'none'
    assert not is_owner(client)
    assert hub_store.confirmation(item) == 'denied'
    assert all(d['revoked'] for d in hub.devices.values())


def test_only_an_owner_can_decide(app, hub):
    client = browser(app)
    wait_for_approval(client, hub)
    owner = local_owner(app)
    [item] = requests_seen(owner)
    lan_stranger = TestClient(IngressApplication(app, 8000), base_url='http://192.168.1.20:8000',
                              client=('192.168.1.60', 1), headers={'Origin': 'http://192.168.1.20:8000'})
    for caller in (lan_stranger, client, browser(app)):
        assert decide(caller, item).status_code == 403
    owner.headers['Origin'] = 'https://attacker.example'
    assert decide(owner, item).status_code == 403
    assert poll(client).json()['status'] == 'waiting'


def test_approved_browser_can_approve_the_next_one(app, hub):
    first, _, _ = signed_in_browser(app, hub)
    second = browser(app, ip='198.51.100.9')
    code = wait_for_approval(second, hub)['match_code']
    item = next(r for r in requests_seen(first) if r.get('browser_sign_in', {}).get('match_code') == code)
    assert decide(first, item).status_code == 200
    assert poll(second).json()['status'] == 'signed_in'


# ── A browser's record belongs to its own sign-in ───────────────────────────

def _enroll_again(app, hub, item, monkeypatch, platform='android'):
    """A second sign-in for the same record."""
    real, name = hub.answer, item['device_name']

    def answer(method, path, body, authorization):
        if path.endswith('/exchange'):
            return 200, {'account_id': ACCOUNT, 'device_id': item['hub_device_id'], 'device_name': name}
        return real(method, path, body, authorization)

    monkeypatch.setattr(hub, 'answer', answer)
    hub.devices[item['hub_device_id']]['revoked'] = False
    response = browser(app, ip='198.51.100.66').post('/api/v1/mobile/hub/enroll', json={
        'ticket': 't' * 43, 'install_proof': 'p' * 43,
        'device_info': {'device_id': item['hub_device_id'], 'device_name': name, 'platform': platform,
                        'capabilities': {}}})
    monkeypatch.setattr(hub, 'answer', real)
    return response


def _record(item):
    client, device = database.get_paired_client(item['paired_client_id']), database.get_mobile_device(item['device_id'])
    return {**{k: client[k] for k in ('platform', 'revoked_at', 'session_token_hash')},
            **{'device_' + k: device[k] for k in ('id', 'platform', 'api_key_hash', 'revoked_at')}}


@pytest.mark.parametrize('platform', ['android', 'browser'])
@pytest.mark.parametrize('state', ['waiting', 'approved', 'revoked'])
def test_another_sign_in_cannot_renew_a_browsers_record(app, hub, monkeypatch, state, platform):
    if state == 'waiting':
        client, owner = browser(app), local_owner(app)
        code = wait_for_approval(client, hub)['match_code']
        [item] = requests_seen(owner)
    else:
        client, owner, item = signed_in_browser(app, hub)
        if state == 'revoked':
            assert owner.delete('/api/v1/pairing/clients/' + item['paired_client_id']).status_code == 204
    before = _record(item)
    response = _enroll_again(app, hub, item, monkeypatch, platform)
    # The request model has no 'browser' platform for apps, so that one stops even earlier.
    assert response.status_code == (422 if platform == 'browser' else 409) and 'api_key' not in response.text
    assert _record(item) == before
    if state == 'waiting':
        [same] = requests_seen(owner)
        assert same['browser_sign_in']['match_code'] == code
        assert decide(owner, same).status_code == 200 and poll(client).json()['status'] == 'signed_in'
    elif state == 'approved':
        assert is_owner(client)
    else:
        assert decide(owner, item).status_code == 409 and not is_owner(client)


def test_a_pairing_code_cannot_renew_a_browsers_record(app, hub):
    _, owner, item = signed_in_browser(app, hub)
    assert owner.delete('/api/v1/pairing/clients/' + item['paired_client_id']).status_code == 204
    assert owner.delete('/api/v1/mobile/devices/' + item['device_id']).status_code == 204
    hub.devices[item['hub_device_id']]['revoked'] = False
    grant = owner.post('/api/v1/pairing/grants', json={})
    assert grant.status_code in (200, 201), grant.text
    response = browser(app, ip='198.51.100.66').post('/api/v1/mobile/register', json={
        'pairing_code': grant.json()['code'], 'account_repair': 'scoped-v1',
        'device_info': {'device_id': item['device_id'], 'device_name': 'Phone', 'platform': 'android', 'capabilities': {}}})
    assert response.status_code == 409, response.text
    assert database.get_paired_client(item['paired_client_id'])['revoked_at']
    assert database.get_mobile_device(item['device_id']) is None


def test_a_browser_is_approved_only_during_its_own_sign_in(app, hub, test_db):
    client, owner = browser(app), local_owner(app)
    wait_for_approval(client, hub)
    [item] = requests_seen(owner)
    record = hub_store.ownership(item['device_id'])
    test_db.execute('DELETE FROM owner_browser_signins')
    test_db.commit()
    assert decide(owner, item).status_code == 409
    with pytest.raises(ValueError):
        hub_store.confirm_device(record, True)
    assert hub_store.confirmation(record) == 'pending'
    assert decide(owner, item, False).status_code == 200  # It can still be turned away.


# ── An owner password comes first ───────────────────────────────────────────

def test_container_install_needs_an_owner_password_first(app, hub, monkeypatch):
    monkeypatch.setattr(owner_auth, 'container_install', lambda: True)
    waiting, owner = browser(app), local_owner(app)
    wait_for_approval(waiting, hub)
    [item] = requests_seen(owner)
    database.delete_system_setting(owner_auth.PASSWORD_KEY)
    calls = len(hub.calls)
    client = browser(app, ip='198.51.100.9')
    status = client.get('/api/v1/owner/status').json()
    assert (status['account_sign_in'], status['account_sign_in_needs_password']) == (False, True)
    refused = client.post('/api/v1/auth/browser/start')
    assert refused.status_code == 409 and 'owner password' in refused.json()['detail']
    assert 'set-cookie' not in refused.headers and len(hub.calls) == calls
    # A request from before cannot be approved either, only denied.
    blocked = decide(owner, item)
    assert blocked.status_code == 409 and 'owner password' in blocked.json()['error']
    assert poll(waiting).json()['status'] == 'waiting'
    database.set_system_setting(owner_auth.PASSWORD_KEY, 'set again')
    status = client.get('/api/v1/owner/status').json()
    assert (status['account_sign_in'], status['account_sign_in_needs_password']) == (True, False)
    assert decide(owner, item).status_code == 200


def test_desktop_and_native_installs_need_no_password(app, hub, monkeypatch):
    """There the app window is the owner, and a password is optional."""
    database.delete_system_setting(owner_auth.PASSWORD_KEY)
    monkeypatch.setattr(owner_auth, 'container_install', lambda: False)
    client, _, _ = signed_in_browser(app, hub)
    assert is_owner(client)


# ── Time and volume ─────────────────────────────────────────────────────────

def _age(test_db, minutes):
    past = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    test_db.execute('UPDATE owner_browser_signins SET expires_at=?', (past,))
    test_db.commit()


@pytest.mark.parametrize('approved', [False, True])
def test_unfinished_request_expires_and_leaves_no_device(app, hub, test_db, approved):
    client, owner = browser(app), local_owner(app)
    wait_for_approval(client, hub)
    [item] = requests_seen(owner)
    deadline = datetime.fromisoformat(item['api_key_expires_at']) - datetime.now(timezone.utc)
    assert timedelta(minutes=14) < deadline <= timedelta(minutes=15)
    if approved:
        assert decide(owner, item).status_code == 200
    _age(test_db, 1)
    assert poll(client).json()['status'] == 'expired' and 'session' not in client.cookies
    [left] = requests_seen(owner)
    assert left['revoked_at'] and 'browser_sign_in' not in left
    assert owner.get('/api/v1/pairing/clients').json()['clients'] == []
    assert all(d['revoked'] for d in hub.devices.values())


def test_requests_are_limited(app, hub):
    for index in range(browser_signins.MAX_WAITING):
        wait_for_approval(browser(app, ip=f'203.0.113.{index + 1}'), hub)
    full = browser(app, ip='203.0.113.99').post('/api/v1/auth/browser/start')
    assert full.status_code == 429 and 'waiting for approval' in full.json()['detail']


def test_a_stranger_cannot_use_up_the_account_service(app, hub):
    mine = browser(app)
    begun = start(mine)
    codes = [browser(app, ip='203.0.113.50').post('/api/v1/auth/browser/start').status_code for _ in range(8)]
    assert codes == [200] * 3 + [429] * 5
    for index in range(60):
        browser(app, ip=f'198.51.100.{index}').post('/api/v1/auth/browser/start')
        browser(app, ip=f'192.0.2.{index}').post('/api/v1/auth/browser/poll', json={'completion_secret': 'A' * 43})
    # Twenty starts a minute from everyone, three of them refused before the service was asked.
    assert len(hub.calls) == 17
    # Neither the starts nor made-up codes keep a sign-in under way from finishing.
    assert poll(mine, hub.sign_in(begun['request_id'])).json()['status'] == 'waiting'


@pytest.mark.parametrize('addresses', [
    ['198.51.100.7'], ['2001:db8:1:2::1', '2001:db8:1:2:ffff::9', '2001:db8:1:2:3:4:5:6']])
@pytest.mark.parametrize('cancels', [False, True])
def test_one_address_cannot_fill_the_account_services_places(app, hub, addresses, cancels):
    from tests.api.fake_account_hub import OPEN_LOGINS
    replies = []
    for index in range(OPEN_LOGINS + 5):
        routes._starts.reset(), routes._all_starts.reset()  # As if it kept trying, a few each minute.
        stranger = browser(app, ip=addresses[index % len(addresses)])
        replies.append(stranger.post('/api/v1/auth/browser/start'))
        if cancels:
            # The account service keeps a cancelled one open until it times out.
            assert stranger.post('/api/v1/auth/browser/cancel').status_code == 200
    assert [r.status_code for r in replies] == [200] * 3 + [429] * (OPEN_LOGINS + 2)
    assert len(hub.logins) == 3 and 'not finished' in replies[-1].json()['detail']
    routes._starts.reset(), routes._all_starts.reset()
    for ip in ('203.0.113.7', '2001:db8:1:3::1'):
        assert wait_for_approval(browser(app, ip=ip), hub)['status'] == 'waiting'


def test_a_refused_start_keeps_the_sign_in_that_is_open(app, hub, test_db):
    mine = browser(app)
    begun = [start(mine) for _ in range(3)][-1]
    refused = mine.post('/api/v1/auth/browser/start')
    assert refused.status_code == 429 and 'not finished' in refused.json()['detail']
    assert poll(mine, hub.sign_in(begun['request_id'])).json()['status'] == 'waiting'
    # Finished or timed out, a sign-in no longer counts, and an outage leaves none behind.
    test_db.execute("UPDATE owner_browser_signins SET expires_at='2020-01-01T00:00:00+00:00' WHERE device_id IS NULL")
    test_db.commit()
    hub.down = True
    for _ in range(4):
        routes._starts.reset()
        assert browser(app).post('/api/v1/auth/browser/start').status_code == 503
    hub.down = False
    start(browser(app))


def test_the_waiting_limit_holds_when_browsers_finish_together(app, hub, monkeypatch):
    """All of them pass the early check; the enrollment itself counts again."""
    browsers = [browser(app, ip=f'203.0.113.{index + 1}') for index in range(5)]
    codes = [hub.sign_in(start(client)['request_id']) for client in browsers]
    monkeypatch.setattr(browser_signin, '_check_places', lambda: None)
    replies = [poll(client, code).json() for client, code in zip(browsers, codes)]
    assert [r['status'] for r in replies] == ['waiting'] * 3 + ['failed'] * 2
    assert 'already waiting' in replies[-1]['detail']
    assert len(requests_seen(local_owner(app))) == 3
    assert sum(not d['revoked'] for d in hub.devices.values()) == 3


@pytest.mark.parametrize('how', ['denied', 'revoked'])
def test_a_refused_request_frees_its_place_at_once(app, hub, how):
    """The refused browsers are closed: none of them polls again."""
    owner = local_owner(app)
    refused = [browser(app, ip=f'203.0.113.{index + 1}') for index in range(browser_signins.MAX_WAITING)]
    for client in refused:
        wait_for_approval(client, hub)
    for item in requests_seen(owner):
        if how == 'denied':
            assert decide(owner, item, False).status_code == 200
        else:
            assert owner.delete('/api/v1/pairing/clients/' + item['paired_client_id']).status_code == 204
    assert wait_for_approval(browser(app, ip='203.0.113.99'), hub)['status'] == 'waiting'
    # One that comes back still learns what happened.
    assert poll(refused[0]).json()['status'] == ('denied' if how == 'denied' else 'expired')


def test_an_allowed_browser_that_never_returned_holds_no_waiting_place(app, hub):
    owner = local_owner(app)
    for index in range(browser_signins.MAX_WAITING):
        wait_for_approval(browser(app, ip=f'203.0.113.{index + 1}'), hub)
    for item in requests_seen(owner):
        assert decide(owner, item).status_code == 200
    assert wait_for_approval(browser(app, ip='203.0.113.99'), hub)['status'] == 'waiting'


def test_starting_again_replaces_the_browsers_own_request(app, hub):
    client = browser(app)
    wait_for_approval(client, hub)
    start(client)
    assert browser_signins.waiting() == {}
    assert client.post('/api/v1/auth/browser/cancel').json() == {'status': 'none'}
    assert poll(client).json()['status'] == 'none'


# ── Ending access ───────────────────────────────────────────────────────────

def test_sign_out_is_final_even_while_the_account_service_is_down(app, hub):
    client, _, item = signed_in_browser(app, hub)
    token = client.cookies['session']
    hub.down = True
    account_hub.reset_verification_cache()
    assert client.post('/api/v1/auth/logout').status_code == 200
    hub.down = False
    client.cookies.set('session', token, domain='worker.example.com')
    assert not is_owner(client)
    assert database.get_paired_client(item['paired_client_id'])['revoked_at']


@pytest.mark.parametrize('how', ['sign-out', 'cancel', 'expire', 'start-again', 'deny'])
def test_ending_one_browser_leaves_other_devices_working_in_an_outage(app, hub, test_db, monkeypatch, how):
    # Every request asks the account service, so only the real outage grace keeps the phone working.
    monkeypatch.setattr(type(settings), 'mobile_account_hub_verify_ttl_seconds', property(lambda self: 0.0))
    monkeypatch.setattr(type(settings), 'mobile_account_hub_grace_seconds', property(lambda self: 1800.0))
    phone, client = _phone(app, hub), browser(app)
    owner = local_owner(app)
    if how == 'sign-out':
        client, _, _ = signed_in_browser(app, hub)
    else:
        wait_for_approval(client, hub)
        [item] = [r for r in requests_seen(owner) if r['platform'] == 'browser']
    assert phone.get('/principal').status_code == 200
    hub.down = True
    if how == 'sign-out':
        assert client.post('/api/v1/auth/logout').status_code == 200
    elif how == 'cancel':
        assert client.post('/api/v1/auth/browser/cancel').status_code == 200
    elif how == 'expire':
        _age(test_db, 1)
        browser_signin.expire()
    elif how == 'start-again':
        assert client.post('/api/v1/auth/browser/start').status_code == 503
    else:
        assert decide(owner, item, False).status_code == 200
    assert not is_owner(client)
    response = phone.get('/principal')
    assert response.status_code == 200, response.text


def test_forgetting_a_device_beats_a_check_already_under_way(app, hub, monkeypatch):
    """An answer asked for before the sign-out neither admits the device nor is remembered."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    _, _, item = signed_in_browser(app, hub)
    device = hub_store.ownership(item['device_id'])
    account_hub.reset_verification_cache()
    asked, answer = Event(), Event()
    real = account_hub.call

    def slow(*args, **kwargs):
        result = real(*args, **kwargs)
        asked.set()
        assert answer.wait(5)
        return result

    monkeypatch.setattr(account_hub, 'call', slow)
    with ThreadPoolExecutor(1) as pool:
        check = pool.submit(account_hub.require_active, device)
        assert asked.wait(5)
        account_hub.forget_device(device)
        answer.set()
        with pytest.raises(Exception) as refused:
            check.result(5)
    assert refused.value.status_code == 401
    assert account_hub._verdict_key(device) not in account_hub._verdicts


@pytest.mark.parametrize('how', ['revoke', 'withdraw', 'sign-out'])
async def test_open_sockets_close_at_once(app, hub, monkeypatch, how):
    """Every registry a browser's sockets sit in is told, with periodic checks far away."""
    from app.api import terminals, ws_key_watch
    client, owner, item = await asyncio.to_thread(signed_in_browser, app, hub)
    monkeypatch.setattr(ws_key_watch, 'RECHECK_SECONDS', 3600.0)
    monkeypatch.setattr(terminals, 'AUTH_RECHECK_SECONDS', 3600.0)
    token = client.cookies['session']
    closed = {}

    class Socket:
        def __init__(self, name):
            self.name = name
            self.cookies, self.headers = {'session': token}, {'host': 'worker.example.com', 'origin': WORKER}
            self.scope = {'shuffle.ingress': 'remote', 'shuffle.forwarded_https': True}
            self.url = type('Url', (), {'scheme': 'ws'})()
            self.client = type('Peer', (), {'host': '127.0.0.1'})()
            self.query_params = {}
            self.state = type('State', (), {'mobile_tool_principal': {
                'kind': 'paired', 'principal_id': item['paired_client_id'], 'account_id': ACCOUNT,
                'credential_hash': hashlib.sha256(token.encode()).hexdigest(),
                'owner': 'account:' + ACCOUNT}})()

        async def close(self, code=1000, reason=''):
            closed[self.name] = code

    terminal, watched = Socket('terminal'), Socket('watched')
    assert await terminals.authenticate_terminal_socket(terminal, None) == 'paired:' + item['paired_client_id']
    # The live chat feed is plain HTTP: opened through its route, as this browser.
    database.create_session('chat-1', 'default')
    request = Request({'type': 'http', 'method': 'GET', 'path': '/', 'headers': [], 'query_string': b''})
    request.state.paired_client = await asyncio.to_thread(auth.get_paired_client_from_token, token)
    request.state.paired_credential_hash = hashlib.sha256(token.encode()).hexdigest()
    request.state.is_admin, request.state.api_user = True, None
    response = await events.stream_session_events(request, 'chat-1', token='paired')
    sent = []

    async def receive():
        await asyncio.Event().wait()

    async def send(message):
        sent.append(message)

    feed = asyncio.create_task(response({'type': 'http', 'asgi': {'spec_version': '2.4'}}, receive, send))
    lost = asyncio.Event()
    guard = asyncio.create_task(terminals._hold_authority(terminal, None, 'paired:' + item['paired_client_id'], lost))
    async with ws_key_watch.watch_api_key(watched):
        await asyncio.sleep(0.3)
        assert closed == {} and not feed.done()
        assert any(b'caught_up' in m.get('body', b'') for m in sent)
        if how == 'revoke':
            act = lambda: owner.delete('/api/v1/pairing/clients/' + item['paired_client_id'])
        elif how == 'withdraw':
            act = lambda: decide(owner, item, False)
        else:
            act = lambda: client.post('/api/v1/auth/logout')
        assert (await asyncio.to_thread(act)).status_code in (200, 204)
        for _ in range(100):
            if len(closed) == 2:
                break
            await asyncio.sleep(0.02)
    await asyncio.wait_for(guard, 2)
    # Not wait_for: cancelling the feed looks like a client that left.
    ended, _ = await asyncio.wait({feed}, timeout=2)
    feed.cancel()
    assert ended, 'the live chat feed outlived the browser'
    assert sent[-1] == {'type': 'http.response.body', 'body': b'', 'more_body': False}
    assert closed == {'terminal': 4001, 'watched': 4001} and lost.is_set()
    assert terminals._authority_wakes == {}


def test_removal_on_the_account_and_unlinking_end_access(app, hub):
    client, _, _ = signed_in_browser(app, hub)
    hub.revoke_everywhere()
    account_hub.reset_verification_cache()
    assert not is_owner(client)
    other, _, _ = signed_in_browser(app, hub)
    waiting = browser(app, ip='198.51.100.9')
    wait_for_approval(waiting, hub)
    hub_store.disconnect()
    assert not is_owner(other)
    assert waiting.get('/api/v1/owner/status').json()['account_sign_in'] is False
    assert browser_signins.waiting() == {}


def test_session_ends_after_its_lifetime(app, hub, test_db):
    client, _, item = signed_in_browser(app, hub)
    test_db.execute("UPDATE mobile_devices SET api_key_expires_at='2020-01-01T00:00:00+00:00' WHERE device_id=?",
                    (item['device_id'],))
    test_db.commit()
    assert not is_owner(client)


# ── Account service unreachable ─────────────────────────────────────────────

def test_unreachable_account_service_grants_nothing_and_loses_nothing(app, hub):
    client, owner = browser(app), local_owner(app)
    hub.down = True
    refused = client.post('/api/v1/auth/browser/start')
    assert refused.status_code == 503 and 'did not answer' in refused.json()['detail']
    hub.down = False
    begun = start(client)
    completion = hub.sign_in(begun['request_id'])
    hub.down = True
    assert poll(client, completion).status_code == 503
    hub.down = False
    assert poll(client, completion).json()['status'] == 'waiting'
    [item] = requests_seen(owner)
    hub.down = True
    account_hub.reset_verification_cache()
    assert decide(owner, item).status_code == 503  # An approval needs a live check too.
    hub.down = False
    assert decide(owner, item).status_code == 200
    hub.down = True
    account_hub.reset_verification_cache()
    assert poll(client).status_code == 503 and 'session' not in client.cookies
    hub.down = False
    assert poll(client).json()['status'] == 'signed_in'


def _lose(hub, monkeypatch, wanted, *, answered):
    """Drop one kind of call: the service either never saw it, or its answer got lost."""
    real = hub.answer

    def answer(method, path, body, authorization):
        if wanted(method, path):
            if answered:
                real(method, path, body, authorization)
            raise ConnectionError('lost')
        return real(method, path, body, authorization)

    monkeypatch.setattr(hub, 'answer', answer)
    return real


def test_outage_between_the_exchange_and_the_check_ends_the_attempt(app, hub, monkeypatch):
    client, owner = browser(app), local_owner(app)
    begun = start(client)
    completion = hub.sign_in(begun['request_id'])
    real = _lose(hub, monkeypatch, lambda method, path: method == 'GET' and '/devices/' in path, answered=False)
    ended = poll(client, completion)
    assert ended.status_code == 200 and ended.json()['status'] == 'failed'
    assert 'Start again' in ended.json()['detail'] and PROOF_COOKIE not in client.cookies
    monkeypatch.setattr(hub, 'answer', real)
    # Nothing of the half-finished sign-in is left, here or on the account.
    assert requests_seen(owner) == [] and browser_signins.waiting() == {}
    assert all(d['revoked'] for d in hub.devices.values())
    assert poll(client, completion).json()['status'] == 'none'
    assert wait_for_approval(client, hub)['status'] == 'waiting'


def test_a_lost_exchange_answer_ends_the_attempt_on_the_next_try(app, hub, monkeypatch):
    client = browser(app)
    begun = start(client)
    completion = hub.sign_in(begun['request_id'])
    real = _lose(hub, monkeypatch, lambda method, path: path.endswith('browser-logins/poll'), answered=True)
    assert poll(client, completion).status_code == 503
    monkeypatch.setattr(hub, 'answer', real)
    ended = poll(client, completion).json()
    assert ended['status'] == 'failed' and 'Start again' in ended['detail']
    assert browser_signins.waiting() == {} and not is_owner(client)
    assert wait_for_approval(client, hub)['status'] == 'waiting'


# ── Neighbours of the change ────────────────────────────────────────────────

def test_duplicate_phone_cleanup_leaves_browsers_alone():
    from app.core.account_device_cleanup import stale_entries
    rows = [{'server_id': SERVER, 'account_id': ACCOUNT, 'device_name': 'Safari on iPhone', 'platform': platform,
             'decision': 'approved', 'client_seen': None, 'device_seen': None, 'created_at': created}
            for platform in ('browser', 'android')
            for created in ('2030-01-01T00:00:00+00:00', '2030-02-01T00:00:00+00:00')]
    assert [r['platform'] for r in stale_entries(rows)] == ['android']


@pytest.mark.parametrize('agent,name', [
    (IPHONE, 'Safari on iPhone'), (None, 'Browser'), ('<script>alert(1)</script>', 'Browser'),
    ('Mozilla/5.0 (Macintosh) Version/19 Safari/605', 'Safari on Mac'),
    ('Mozilla/5.0 (Windows NT 10.0) Chrome/140 Safari/537 Edg/140', 'Edge on Windows'),
    ('Mozilla/5.0 (Linux; Android 16) Chrome/140 Mobile Safari/537', 'Chrome on Android')])
def test_browser_names_come_from_known_words_only(agent, name):
    assert browser_signin.describe_browser(agent) == name

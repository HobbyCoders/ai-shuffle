"""A local stand-in for the account service's browser sign-in, no network.

It keeps the rules the worker depends on: the poll secret and the completion
proof are checked by hash, an approved sign-in is handed out once, the sign-in
page only accepts the account that owns the worker, and a revoked device reads
as inactive. ``connection_class`` replaces the pinned TLS connection, so the
worker's own request and error handling runs.
"""
import hashlib
import json
import secrets
import uuid
from datetime import datetime, timedelta, timezone

ORIGIN = 'https://hub.example.com'
SERVER = '11111111-1111-1111-1111-111111111111'
ACCOUNT = '22222222-2222-2222-2222-222222222222'
STRANGER = '99999999-9999-9999-9999-999999999999'
SECRET = 'a' * 64
# Sign-ins one worker may have open at once. Nothing closes one early.
OPEN_LOGINS = 20


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


class FakeAccountHub:
    def __init__(self, origin=ORIGIN):
        self.origin = origin
        self.logins, self.devices, self.tickets, self.calls = {}, {}, {}, []
        self.down = False
        self.authorization_url = None

    # The owner's side, on the account service's own pages.
    def sign_in(self, request_id, account=ACCOUNT):
        """Finish the sign-in page; returns the proof it shows this browser."""
        login = self.logins[request_id]
        if account != ACCOUNT:
            login['status'] = 'denied'
            return None
        proof = secrets.token_urlsafe(32)
        device = str(uuid.uuid4())
        self.devices[device] = {'account_id': account, 'name': login['name'], 'revoked': False}
        login.update(status='approved', completion=_hash(proof), device_id=device)
        return proof

    def phone_ticket(self, device=None, name='Phone'):
        """Sign a phone app in and hand it a one-time ticket for the worker."""
        device, ticket = device or str(uuid.uuid4()), secrets.token_urlsafe(32)
        self.devices.setdefault(device, {'account_id': ACCOUNT, 'name': name, 'revoked': False})
        self.tickets[ticket] = device
        return device, ticket

    def revoke_everywhere(self):
        for device in self.devices.values():
            device['revoked'] = True

    # The worker's side.
    def answer(self, method, path, body, authorization):
        self.calls.append((method, path, body))
        if authorization != 'Bearer ' + SECRET:
            return 401, {'error': 'Unauthorized'}
        prefix = f'/v1/servers/{SERVER}/'
        assert path.startswith(prefix), path
        route = path[len(prefix):]
        if (method, route) == ('POST', 'browser-logins'):
            assert set(body) == {'poll_challenge', 'device_name', 'browser_origin'}
            if len(self.logins) >= OPEN_LOGINS:
                return 429, {'error': 'Too many sign-ins'}
            request_id = secrets.token_urlsafe(32)
            self.logins[request_id] = {'poll': body['poll_challenge'], 'name': body['device_name'],
                                       'origin': body['browser_origin'], 'status': 'pending'}
            return 200, {'request_id': request_id,
                         'authorization_url': self.authorization_url
                         or f'{self.origin}/browser/connect?request_id={request_id}',
                         'expires_at': (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()}
        if (method, route) == ('POST', 'browser-logins/poll'):
            login = self.logins.get(body['request_id'])
            if not login or login['poll'] != _hash(body['poll_secret']):
                return 401, {'error': 'expired'}
            if login['status'] == 'denied':
                return 403, {'error': 'denied'}
            if login['status'] != 'approved' or 'completion_secret' not in body:
                return 200, {'status': 'pending'}
            if login['completion'] != _hash(body['completion_secret']):
                return 401, {'error': 'proof'}
            del self.logins[body['request_id']]
            return 200, {'status': 'approved', 'account_id': ACCOUNT, 'device_id': login['device_id'],
                         'device_name': login['name']}
        if (method, route) == ('POST', 'exchange'):
            device = self.tickets.pop(body['ticket'], None)
            if not device:
                return 401, {'error': 'ticket'}
            return 200, {'account_id': ACCOUNT, 'device_id': device, 'device_name': self.devices[device]['name']}
        if method == 'GET' and route.startswith('devices/'):
            device = self.devices.get(route.rsplit('/', 1)[-1])
            if not device or device['revoked']:
                return 200, {'active': False}
            return 200, {'active': True, 'account_id': device['account_id'], 'device_id': route.rsplit('/', 1)[-1]}
        if method == 'DELETE' and route.startswith('account/devices/'):
            device = self.devices.get(route.rsplit('/', 1)[-1])
            if not device:
                return 404, {'error': 'unknown'}
            device['revoked'] = True
            return 200, {'ok': True}
        if (method, route) == ('GET', 'account'):
            return 200, {'account': {'id': ACCOUNT, 'username': 'owner', 'profile_complete': True},
                         'servers': [{'id': SERVER, 'name': 'Worker', 'url': None, 'current': True}],
                         'devices': [{'id': key, 'name': d['name'], 'platform': 'browser'}
                                     for key, d in self.devices.items() if not d['revoked']]}
        return 404, {'error': 'unknown route'}

    def connection_class(self):
        hub = self

        class Response:
            def __init__(self, status, body):
                self.status, self._raw = status, json.dumps(body).encode()

            def getheader(self, _name):
                return None

            def read(self, _limit=None):
                return self._raw

        class Connection:
            def __init__(self, host, **_kwargs):
                assert 'https://' + host == hub.origin

            def request(self, method, path, body=None, headers=None):
                if hub.down:
                    raise ConnectionError('hub is down')
                self._answer = hub.answer(method, path, json.loads(body) if body else None,
                                          (headers or {}).get('Authorization'))

            def getresponse(self):
                return Response(*self._answer)

            def close(self):
                pass

        return Connection

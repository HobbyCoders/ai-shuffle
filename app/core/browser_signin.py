"""Owner sign-in for a browser at the worker's remote access address.

A browser needs both of these:

1. The HobbyCoders account that owns this worker. The account service signs the
   owner in on its own pages and hands the browser a one-time completion proof;
   this worker redeems it over its own authenticated connection.
2. An approval on this worker, given by someone who is already the owner here.

What each party holds while a sign-in is open:

- The browser: a random value in a ``__Host-`` cookie. The prefix matters:
  workers share a parent domain, and only a ``__Host-`` cookie cannot be planted
  by a page on a neighbouring host.
- This worker: that value's hash, never the value. The secret for the account
  service is derived from it, so the database holds nothing that finishes a
  sign-in.
- No session exists until the approved browser collects one. A waiting browser
  therefore has no credential that any route, socket or stream would accept.

A new phone of that account waits for the same approval (``ask_for_phone``). It
holds a key from its enrollment, which every route refuses until then.
"""
import hashlib
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

from fastapi import HTTPException

from app.core import account_hub, managed_connection, owner_auth, pairing
from app.core.device_keys import KEY_LIFETIME_DAYS
from app.db import browser_signins as store
from app.db import database, mobile_hub

logger = logging.getLogger(__name__)

COOKIE = '__Host-shuffle_sign_in'
APPROVAL_MINUTES = 15
_CODE_ALPHABET = '23456789ABCDEFGHJKMNPQRSTUVWXYZ'
_PROOF = re.compile(r'[A-Za-z0-9_-]{43}')

WRONG_ADDRESS = ("Open this worker at its remote access address to sign in with your HobbyCoders account.")
UNREACHABLE = 'The HobbyCoders account service did not answer. Try again in a moment.'
PASSWORD_FIRST = ('This worker has no owner password yet. Set one first: open AI Shuffle on your home network, '
                  'then sign in here again.')
APPROVE_PASSWORD_FIRST = 'Set an owner password for this worker first, in Settings > Security.'
UNFINISHED = ('Several sign-ins were started from this network and not finished. '
              'Finish one, or wait up to 10 minutes and try again.')
FULL = 'Other devices are already waiting for approval. Allow or deny them in Settings > Devices first.'

_SYSTEMS = (('iPhone', 'iPhone'), ('iPad', 'iPad'), ('Android', 'Android'), ('Windows', 'Windows'),
            ('CrOS', 'ChromeOS'), ('Macintosh', 'Mac'), ('Linux', 'Linux'))
_BROWSERS = (('Edg', 'Edge'), ('OPR/', 'Opera'), ('SamsungBrowser', 'Samsung Internet'),
             ('Firefox', 'Firefox'), ('FxiOS', 'Firefox'), ('CriOS', 'Chrome'), ('Chrome', 'Chrome'),
             ('Safari', 'Safari'))


def describe_browser(user_agent):
    """"Safari on iPhone", built only from known words: the header is untrusted."""
    text = user_agent or ''
    browser = next((name for token, name in _BROWSERS if token in text), 'Browser')
    system = next((name for token, name in _SYSTEMS if token in text), None)
    return f'{browser} on {system}' if system else browser


def _now():
    return datetime.now(timezone.utc)


def _poll_secret(proof):
    return hashlib.sha256(('shuffle-browser-sign-in:' + proof).encode()).hexdigest()


def _match_code():
    text = ''.join(secrets.choice(_CODE_ALPHABET) for _ in range(6))
    return text[:3] + '-' + text[3:]


def available(request):
    """Whether this browser is where account sign-in works: the managed HTTPS address."""
    scope = getattr(request, 'scope', {})
    return bool(scope.get('shuffle.ingress') == 'remote' and scope.get('shuffle.forwarded_https') is True
                and managed_connection.public_origin() and owner_auth.linked_binding())


def needs_password():
    """Whether an owner password must exist before a browser may sign in.

    On the Docker image the password is what makes someone the owner, and only
    an owner may approve. Where the machine itself is the owner (the desktop
    window, a native install) a password is optional and never asked for here.
    """
    return not owner_auth.loopback_owner() and not owner_auth.password_set(exact=True)


def require_remote_origin(request):
    """The managed HTTPS address, from a page of this worker at that address.

    The listener vouches for HTTPS, and the address is the one the account
    service issued, never one taken from the request. Returns that origin.
    """
    if not available(request):
        raise HTTPException(403, WRONG_ADDRESS)
    owner_auth.same_origin(request)
    origin = managed_connection.public_origin()
    if request.headers.get('origin') != origin:
        raise HTTPException(403, WRONG_ADDRESS)
    return origin


def _forget_registration(owner):
    """Remove one browser from the account's device list, if the service answers.

    Local revocation already ended its access; the account page keeps showing
    a leftover entry, which the owner can remove there.
    """
    binding = mobile_hub.get_binding()
    if not binding or not binding['active'] or binding['server_id'] != owner['server_id']:
        return
    try:
        account_hub.call(binding, 'DELETE', 'account/devices/' + account_hub.identifier(owner['hub_device_id']))
    except (HTTPException, ValueError):
        logger.info('Could not remove a signed-out browser from the account; it has no access here')
    finally:
        account_hub.forget_device(owner)


def end_access(owner):
    """Revoke an account browser here and close its open sockets, then tidy the account."""
    from app.api.ws_key_watch import close_paired_client_sockets
    if not database.revoke_paired_client(owner['paired_client_id']):
        return False
    close_paired_client_sockets(owner['paired_client_id'])
    _forget_registration(owner)
    return True


def _discard(row):
    if row and row['device_id']:
        owner = store.account_browser(device_id=row['device_id'])
        if owner:
            end_access(owner)


def expire():
    """Drop timed-out sign-ins and the devices nobody approved or collected."""
    for row in store.remove_expired():
        _discard(row)


def cancel(proof):
    """Stop this browser's sign-in. A device that was waiting is revoked."""
    if proof and _PROOF.fullmatch(proof):
        proof_hash = owner_auth.digest(proof)
        if not store.abandon(proof_hash):
            _discard(store.remove(proof_hash))


def _check_places():
    """An early, polite refusal. The enrollment itself counts again, under a lock."""
    if not store.places_left():
        raise HTTPException(429, FULL)


def start(origin, browser_name, client_ip, previous=None):
    """Open a sign-in at the account service. Returns (cookie value, reply)."""
    binding = owner_auth.linked_binding()
    if not binding:
        raise HTTPException(409, 'This worker is not linked to a HobbyCoders account.')
    if needs_password():
        raise HTTPException(409, PASSWORD_FIRST)
    expire()
    proof = secrets.token_urlsafe(32)
    proof_hash = owner_auth.digest(proof)
    try:
        store.reserve(proof_hash, binding['server_id'], _match_code(), browser_name, client_ip,
                      _now() + timedelta(minutes=10))
    except store.TooManyOpen:
        raise HTTPException(429, UNFINISHED) from None
    try:
        # Only now: a refused start leaves the sign-in that is open as it was.
        cancel(previous)
        _check_places()
        request_id, url, expires = _open(binding, proof, origin, browser_name)
    except HTTPException:
        store.remove(proof_hash)
        raise
    store.opened(proof_hash, request_id, expires)
    return proof, {'status': 'signing_in', 'request_id': request_id, 'authorization_url': url,
                   'account_origin': owner_auth.browser_origin(), 'expires_at': expires.isoformat()}


def _open(binding, proof, origin, browser_name):
    """Open the sign-in at the account service. Returns (request id, page, expiry)."""
    try:
        result = account_hub.call(binding, 'POST', 'browser-logins', {
            'poll_challenge': owner_auth.digest(_poll_secret(proof)),
            'device_name': browser_name, 'browser_origin': origin})
    except HTTPException as exc:
        logger.info('Browser sign-in could not start: %s', exc.detail)
        raise HTTPException(503, UNREACHABLE) from None
    request_id, url = result.get('request_id'), result.get('authorization_url')
    try:
        # The page we send the owner to is pinned to the configured account
        # service, whatever the reply says.
        target, trusted = urlsplit(url), urlsplit(owner_auth.browser_origin())
        expires = datetime.fromisoformat(result['expires_at'].replace('Z', '+00:00'))
        if (not isinstance(request_id, str) or not _PROOF.fullmatch(request_id)
                or target.scheme != 'https' or target.netloc != trusted.netloc
                or target.username or target.password or target.fragment
                or not _now() < expires <= _now() + timedelta(minutes=11)):
            raise ValueError
    except (TypeError, ValueError, KeyError, AttributeError):
        logger.warning('The account service returned an unusable browser sign-in')
        raise HTTPException(503, UNREACHABLE) from None
    return request_id, url, expires


def _exchange(proof, row, binding, completion=None):
    body = {'request_id': row['request_id'], 'poll_secret': _poll_secret(proof)}
    if completion:
        body['completion_secret'] = completion
    try:
        return account_hub.call(binding, 'POST', 'browser-logins/poll', body)
    except HTTPException as exc:
        if exc.status_code in (401, 403) or account_hub.hub_status(exc) in (401, 403):
            return None
        raise HTTPException(503, UNREACHABLE) from None


def _redeem(proof, row, binding, completion):
    """Exchange the completion proof for the owner's identity and enroll a waiting device.

    The account service hands an identity out once. When it cannot be checked
    right after, nothing about it is kept: the sign-in is over. Returns why,
    or None once the device waits for approval.
    """
    _check_places()
    result = _exchange(proof, row, binding, completion)
    if result is None:
        # A mistyped code, or a sign-in that is over: refused on the account
        # page, or already handed out in an answer that got lost on the way.
        if _exchange(proof, row, binding) is None:
            return 'The account service has ended that sign-in. Start again.'
        raise HTTPException(409, 'That code was not accepted. Copy it again from the account page.')
    if result.get('status') != 'approved':
        raise HTTPException(409, 'Finish signing in on the account page first.')
    try:
        identity = {name: account_hub.identifier(result.get(name)) for name in ('account_id', 'device_id')}
    except ValueError:
        return 'The account service did not confirm that sign-in. Start again.'
    identity.update(server_id=binding['server_id'], device_name=row['browser_name'])
    # The device must belong to the account that owns this worker, checked now.
    device = {'server_id': binding['server_id'], 'account_id': identity['account_id'],
              'hub_device_id': identity['device_id']}
    try:
        account_hub.require_active(device, fresh=True)
    except HTTPException as exc:
        if exc.status_code < 500:
            return 'That account does not own this worker.'
        _forget_registration(device)
        return ('You signed in, but the account service stopped answering before this worker could check '
                'the account. Start again.')
    from app.core.models import DeviceCapabilities
    try:
        # The key belongs to nobody: its value is discarded here. Its expiry is
        # the approval deadline, which the approval itself also checks.
        mobile_hub.enroll(identity, SimpleNamespace(platform='browser', capabilities=DeviceCapabilities()),
                          owner_auth.digest(secrets.token_hex(32)), _now() + timedelta(minutes=APPROVAL_MINUTES),
                          ['controller', 'web:session'], scoped=True, browser_signin=owner_auth.digest(proof))
    except store.SignInsFull:
        _forget_registration(device)
        return FULL
    except ValueError:
        return 'That sign-in expired. Start again.'


def ask_for_phone(owner, client_ip):
    """A new phone tries to open this worker: show the owner its request.

    Returns the open request and whether to tell the owner now, or None when the
    owner has just decided. Raises ``store.SignInsFull`` while every waiting
    place is taken: the next try gets a request once one is free.
    """
    account_hub.require_active(owner)
    expire()
    return store.ask(owner, _match_code(), client_ip, _now() + timedelta(minutes=APPROVAL_MINUTES))


def finishing(proof):
    """Whether this cookie proves an open sign-in that still needs its completion."""
    row = store.get(owner_auth.digest(proof)) if proof and _PROOF.fullmatch(proof) else None
    return bool(row and not row['device_id'])


def poll(proof, completion=None):
    """Where this browser's sign-in stands. Returns (reply, session or None).

    ``session`` is ``(token, expires, account_id)``, returned exactly once and
    only for an approved browser.
    """
    if not proof or not _PROOF.fullmatch(proof):
        return {'status': 'none'}, None
    proof_hash = owner_auth.digest(proof)
    row, binding = store.get(proof_hash), owner_auth.linked_binding()
    if not row or not binding or binding['server_id'] != row['server_id']:
        cancel(proof)
        return {'status': 'expired'}, None
    newly_waiting = False
    if not row['device_id']:
        if completion is None:
            return {'status': 'signing_in', 'request_id': row['request_id'],
                    'account_origin': owner_auth.browser_origin(), 'expires_at': row['expires_at']}, None
        ended = _redeem(proof, row, binding, completion)
        # A completion sent twice may already have a waiting device: keep that one.
        if ended and store.abandon(proof_hash):
            return {'status': 'failed', 'detail': ended}, None
        row, newly_waiting = store.get(proof_hash), True
        if not row:
            return {'status': 'expired'}, None
    owner = store.account_browser(device_id=row['device_id'])
    if owner is None:
        denied = mobile_hub.ownership(row['device_id'])
        store.remove(proof_hash)
        return {'status': 'denied' if denied and mobile_hub.confirmation(denied) == 'denied' else 'expired'}, None
    if mobile_hub.confirmation(owner) != 'approved':
        return {'status': 'waiting', 'match_code': row['match_code'], 'browser_name': row['browser_name'],
                'expires_at': row['expires_at'], 'new': newly_waiting}, None
    try:
        account_hub.require_active(owner, fresh=True)
    except HTTPException as exc:
        if exc.status_code >= 500:
            raise HTTPException(503, UNREACHABLE) from None
        cancel(proof)
        return {'status': 'expired'}, None
    token, expires = pairing.generate_controller_session(), _now() + timedelta(days=KEY_LIFETIME_DAYS)
    if not store.collect(proof_hash, owner, pairing.hash_controller_session(token), expires):
        return {'status': 'expired'}, None
    owner_auth.preference_identity()
    return {'status': 'signed_in'}, (token, expires, owner['account_id'])


def sign_out(token):
    """Sign an account browser out for good. Returns its device id, or None.

    The next sign-in is a new browser that needs a new approval. Works while
    the account service is unreachable.
    """
    if not token or not token.startswith(pairing.PAIRED_SESSION_PREFIX):
        return None
    owner = store.account_browser(session_token_hash=pairing.hash_controller_session(token))
    if owner is None or not end_access(owner):
        return None
    return owner['paired_client_id']

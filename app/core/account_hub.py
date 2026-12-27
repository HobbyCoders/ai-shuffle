"""Account-hub backchannel. Product or administrator-selected origin, pinned TLS.

MOBILE_ACCOUNT_HUB_URL may override the product default. No caller-selected
origin is trusted, no proxy environment is inherited, and DNS is resolved once
per connection with every address checked before connecting to a pinned IP.
"""
from concurrent.futures import Future, TimeoutError
import http.client
import ipaddress
import json
import logging
import re
import socket
import ssl
import threading
import time
from urllib.parse import urlsplit
from fastapi import HTTPException
from app.core.managed_credentials import secret_for
from app.core.config import settings
from app.db import mobile_hub as store

logger = logging.getLogger(__name__)

# Username rules mirror the hub's PATCH .../account validation.
USERNAME_PATTERN = re.compile(r'^[a-z0-9][a-z0-9_.-]{2,63}$')
USERNAME_HINT = 'Use 3–64 letters, numbers, underscores, periods or hyphens, starting with a letter or number.'
ACCOUNT_PROFILE_ERRORS = {
    400: USERNAME_HINT,
    401: 'This worker is no longer linked to its account. Sign in again.',
    409: 'That username is already taken.',
    429: 'Too many username changes. Try again in a few minutes.',
}

# Recent positive device verdicts: (server_id, hub_device_id, account_id) -> monotonic
# time of the last hub confirmation. Every paired-client request (middleware,
# route dependency, WebSocket handshake) used to make its own live hub call, and
# the hub caps a source IP at 120 requests a minute, so one busy phone session
# rate-limited this worker and every request failed 503. The cache bounds hub
# traffic to one call per device per TTL and lets a hub outage ride on the last
# confirmation for a grace window. A revoked answer drops the entry immediately;
# any answer that did not confirm the device is replayed for one TTL (_failures). Local checks (binding active, device row,
# key expiry) still run on every request.
_VERDICT_LOCK = threading.Lock()
_verdicts: dict = {}
# The hub's last answer that did not confirm a device (refusal, outage, rate
# limit): key -> (monotonic time, HTTPException). It is replayed for one TTL so
# that a refused or failing device still costs at most one hub call per TTL; an
# open phone socket re-checks every 30 s and was asking on every one (#1424).
_failures: dict = {}
_verification_flights: dict = {}
_verification_generation = 0
# One device's own part of the generation: signing it out must not make this
# worker forget, or refuse, every other device while the hub is down.
_device_generations: dict = {}
# Hub answers are written in the order their checks started, never the order
# they finish: each check takes a ticket, and a cache write (confirm, refusal,
# remembered failure) for a device is dropped if a later-started check already
# wrote. Otherwise a slow check from before a sign-in could overwrite the
# sign-in's fresh answer, in either direction (#1424). The record lives only
# while that device has a check open: key -> [open checks, last written
# ticket]. It is never evicted under load, and once no check is open every
# later check has a higher ticket, so nothing is lost by dropping it.
_check_ticket = 0
_open_checks: dict = {}
_VERDICT_CAP = 2048

# Badge metadata only: never consulted by authorization or revocation checks.
_DISPLAY_LOCK = threading.Lock()
_display_entry = None
_DISPLAY_TTL = 60.0
_DISPLAY_RETRY = 10.0


def reset_display_cache():
    global _display_entry
    with _DISPLAY_LOCK:
        _display_entry = None


def _display_identity(binding):
    if not binding or not binding.get('active'):
        return None
    return tuple(binding.get(k) for k in (
        'hub_url', 'server_id', 'linked_by', 'encrypted_secret', 'instance_id'))


def account_display(binding):
    """Single-flight, bounded display cache for the current worker binding.

    A rename/sign-out invalidates even in-flight results. Read the local binding
    again before returning: an old account's response must not cross a relink.
    Failures briefly back off; expired names are never served on hub failure.
    """
    global _display_entry
    key = _display_identity(binding)
    if key is None:
        raise HTTPException(409, 'Sign in to a Shuffle account first')
    with _DISPLAY_LOCK:
        entry = _display_entry
        leader = entry is None or entry['key'] != key or entry['expires'] <= time.monotonic()
        if leader:
            entry = {'key': key, 'future': Future(), 'expires': time.monotonic() + 5.0}
            _display_entry = entry
    if leader:
        ttl = _DISPLAY_TTL
        try:
            account = call(binding, 'GET', 'account').get('account')
            if not isinstance(account, dict) or not isinstance(account.get('username'), str):
                raise HTTPException(503, 'Account profile unavailable')
            # Do not retain the account's worker/device inventory or credentials.
            value = {'account': {k: account.get(k) for k in ('id', 'username', 'profile_complete')}}
            entry['future'].set_result(value)
        except Exception as exc:
            ttl = _DISPLAY_RETRY
            entry['future'].set_exception(exc)
        finally:
            with _DISPLAY_LOCK:
                entry['expires'] = time.monotonic() + ttl
    try:
        value = entry['future'].result(timeout=5)
    except TimeoutError:
        raise HTTPException(503, 'Account profile unavailable') from None
    current_key = _display_identity(store.get_binding())
    with _DISPLAY_LOCK:
        if current_key != key or _display_entry is not entry:
            raise HTTPException(409, 'Account connection changed. Try again.')
    return value


def _verdict_key(owner):
    return (owner['server_id'], owner['hub_device_id'], owner['account_id'])


def _verdict_age(key):
    with _VERDICT_LOCK:
        confirmed_at = _verdicts.get(key)
    return None if confirmed_at is None else time.monotonic() - confirmed_at


def _open_check(key):
    """Open a check that may write the cache; its ticket orders it. Lock held."""
    global _check_ticket
    _check_ticket += 1
    _open_checks.setdefault(key, [0, 0])[0] += 1
    return _check_ticket


def _may_write(key, ticket):
    """True and record the write if no later-started check wrote. Lock held,
    and only while this check is open, so the device's record exists."""
    record = _open_checks[key]
    if record[1] > ticket:
        return False
    record[1] = ticket
    return True


def _close_check(key):
    """Lock held. The last open check for a device drops its record."""
    record = _open_checks[key]
    record[0] -= 1
    if record[0] == 0:
        del _open_checks[key]


def reset_verification_cache():
    """Drop every remembered hub verdict (sign-out, tests)."""
    global _verification_generation
    with _VERDICT_LOCK:
        _verdicts.clear()
        _failures.clear()
        _verification_generation += 1


def forget_device(owner):
    """Drop what is remembered about one device that lost its access here.

    A check of it already under way is refused and not remembered. Other
    devices keep their confirmations, and with them the outage grace.
    """
    key = _verdict_key(owner)
    with _VERDICT_LOCK:
        _verdicts.pop(key, None)
        _failures.pop(key, None)
        _device_generations[key] = _device_generations.pop(key, 0) + 1
        if len(_device_generations) > _VERDICT_CAP:
            _device_generations.pop(next(iter(_device_generations)))


def _generation(key):
    return _verification_generation, _device_generations.get(key, 0)


def _replay(failure):
    """A fresh copy of a remembered failure: same class and fields, own traceback."""
    clone = type(failure).__new__(type(failure), *failure.args)
    clone.__dict__.update(failure.__dict__)
    return clone


def _remember_refusal(key, generation, ticket, failure):
    """The hub refused this device: drop its confirmation and replay the refusal."""
    with _VERDICT_LOCK:
        if generation != _generation(key) or not _may_write(key, ticket):
            return
        _verdicts.pop(key, None)
        _failures[key] = (time.monotonic(), failure)
        if len(_failures) > _VERDICT_CAP:
            _failures.pop(min(_failures, key=lambda k: _failures[k][0]), None)


def _remember_failure(key, generation, ticket, failure):
    """Replay this hub answer for one TTL, unless a sign-out reset or a later check came between."""
    with _VERDICT_LOCK:
        if generation != _generation(key) or not _may_write(key, ticket):
            return
        _failures[key] = (time.monotonic(), failure)
        if len(_failures) > _VERDICT_CAP:
            _failures.pop(min(_failures, key=lambda k: _failures[k][0]), None)


def configured_origin():
    return settings.mobile_account_hub_url.rstrip('/')


def trusted_origin(value):
    configured = configured_origin()
    for candidate in (value, configured):
        u = urlsplit(candidate)
        if (not candidate or u.scheme != 'https' or not u.hostname or u.username
                or u.password or u.query or u.fragment or u.path not in ('', '/')
                or u.port not in (None, 443) or any(ch.isspace() for ch in candidate)
                or '%' in candidate or '@' in candidate or '?' in candidate or '#' in candidate):
            raise ValueError('Administrator must configure an HTTPS account hub origin')
        host = u.hostname
        if host == 'localhost' or host.endswith(('.localhost', '.local', '.internal')):
            raise ValueError('Public hub required')
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            if not address.is_global:
                raise ValueError('Public hub required')
    if value.rstrip('/') != configured.rstrip('/'):
        raise ValueError('Hub does not match administrator-selected origin')
    return configured.rstrip('/')


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-f0-9-]{36}', value):
        raise ValueError('Invalid hub identity')
    return value


class _PinnedHTTPS(http.client.HTTPSConnection):
    def connect(self):
        addresses = socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
            raise ValueError('Public hub required')
        raw = socket.create_connection((addresses[0][4][0], 443), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except Exception:
            raw.close()
            raise


_recent_authorization = {}

# The worker's one background account check: the network directory poll
# (app.network.hub) every ten minutes. Any successful network call proves this
# server is still active, so the remote-access supervisor reuses that proof for
# one interval plus a minute of slack instead of asking ``status`` on its own
# (the review in the private archive).
BACKGROUND_CHECK_SECONDS = 600.0
AUTHORIZATION_REUSE_SECONDS = BACKGROUND_CHECK_SECONDS + 60.0
# Network routes the hub answers only for an active, unrevoked server.
_AUTHORIZING_SUFFIXES = ('network', 'network/pending')

# The hub answers 503 with Retry-After when an operator kill switch is on
# (android/hub/src/switches.ts). Until then every call is answered locally, so
# no loop on this worker keeps asking a paused hub. Keyed by hub origin.
_paused_until = {}
_MAX_RETRY_AFTER = 6 * 3600.0


class HubResponseError(HTTPException):
    """A failed hub call.

    ``status_code`` stays 503 so existing callers keep treating it as
    "unavailable". ``hub_status`` is what the hub answered (None when it was
    not reached) and ``retry_after`` its Retry-After in seconds, if any.
    ``hub_error`` is an allow-listed push error code, never arbitrary hub text.
    """

    def __init__(self, detail, hub_status=None, retry_after=None, *, hub_error=None):
        super().__init__(status_code=503, detail=detail)
        self.hub_status = hub_status
        self.retry_after = retry_after
        self.hub_error = hub_error


class TunnelLimitError(HubResponseError):
    """The hub refused a new managed tunnel: the account is at its cap.

    The hub answers 409 ``{"code": "tunnel_limit", "limit", "used",
    "licensed"}`` on activate and connector calls (android/hub
    src/tunnel-capacity.ts). Only those three numbers are kept; the hub's own
    text is not echoed.
    """

    def __init__(self, limit, used, licensed, retry_after=None):
        super().__init__('Account tunnel limit reached', 409, retry_after)
        self.limit = limit
        self.used = used
        self.licensed = licensed


# Calls that may make the hub build a managed tunnel; the hub uses the account plan.
TUNNEL_SUFFIXES = ('activate', 'connector')


def _tunnel_limit(response, retry):
    """The hub's tunnel_limit refusal, or None for any other 409 body."""
    try:
        body = json.loads(response.read(4097)[:4096])
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(body, dict) or body.get('code') != 'tunnel_limit':
        return None
    count = lambda v: v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 1000 else None
    limit, used = count(body.get('limit')), count(body.get('used'))
    if limit is None or used is None:
        return None
    return TunnelLimitError(limit, used, body.get('licensed') is True, retry)


def tunnel_limit(exc):
    """The TunnelLimitError behind a failed hub call, or None."""
    return exc if isinstance(exc, TunnelLimitError) else None


# Only these machine codes may leave a push error body. Never echo arbitrary
# relay text: it could contain a registration token or request details.
_PUSH_ERROR_CODES = frozenset({
    'push_disabled', 'push_unconfigured', 'push_unavailable', 'push_rate_limited',
    'push_upstream_unavailable', 'push_upstream_invalid', 'push_upstream_rejected',
    'push_pending', 'token_invalid', 'worker_not_registered', 'invalid_push',
    'request_id_reused', 'unauthorized', 'bad_shape',
})


def _push_error(response):
    try:
        code = json.loads(response.read(4097)).get('error')
        return code if isinstance(code, str) and code in _PUSH_ERROR_CODES else None
    except Exception:
        return None


def hub_status(exc):
    return getattr(exc, 'hub_status', None)


def retry_after(exc):
    return getattr(exc, 'retry_after', None)


def _parse_retry_after(value):
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None  # HTTP-date form is not used by the hub.
    if seconds != seconds or seconds < 0:
        return None
    return min(seconds, _MAX_RETRY_AFTER)


def call(binding, method, suffix, body=None, *, credential=None, max_bytes=16384, timeout=None):
    """Bounded, nonredirecting request; never include hub bodies or secrets in errors.

    ``max_bytes`` caps the response (16 KiB by default; the network feed
    passes more). ``timeout`` overrides the per-route default.
    """
    conn = None
    detail = 'Account hub authorization unavailable'
    status = wait = error_code = None
    try:
        origin = trusted_origin(binding['hub_url'])
        server = identifier(binding['server_id'])
        remaining = _paused_until.get(origin, 0) - time.monotonic()
        if remaining > 0:
            raise HubResponseError('Account hub is paused', 503, remaining)
        if timeout is None:
            timeout = 65 if suffix in ('activate', 'connector') else 4
        conn = _PinnedHTTPS(urlsplit(origin).hostname, timeout=timeout, context=ssl.create_default_context())
        conn.request(method, f'/v1/servers/{server}/{suffix}',
                     body=json.dumps(body) if body is not None else None,
                     headers={'Authorization': 'Bearer ' + (credential if credential is not None else secret_for(binding)),
                              'Content-Type': 'application/json', 'Accept': 'application/json'})
        response = conn.getresponse()
        if response.status != 200:
            status = response.status
            getheader = getattr(response, 'getheader', None)  # Test doubles may omit headers.
            wait = _parse_retry_after(getheader('Retry-After') if getheader else None)
            if status == 503 and wait:
                _paused_until[origin] = time.monotonic() + wait
            if response.status in (401, 403):
                _recent_authorization.pop(_authorization_key(binding), None)
            if response.status == 409 and suffix in TUNNEL_SUFFIXES:
                refused = _tunnel_limit(response, wait)
                if refused:
                    from app.core.license import invalidate_plan_cache
                    invalidate_plan_cache()
                    logger.warning('Account hub refused a remote connection: tunnel limit %s of %s (licensed: %s)',
                                   refused.used, refused.limit, refused.licensed)
                    raise refused
            if suffix.startswith('browser-logins') and response.status in (401, 403):
                raise HTTPException(response.status, 'Account sign-in expired or authorization was rejected.')
            if suffix.startswith('account/') and response.status in (401, 403, 404, 409):
                messages = {
                    401: 'This worker is no longer linked to its account. Sign in again.',
                    403: 'Account revocation is not allowed for this worker.',
                    404: 'Registration unavailable, or the account service needs an update.',
                    409: 'Use Sign out to disconnect this worker.',
                }
                raise HTTPException(response.status, messages[response.status])
            if suffix == 'account' and response.status in ACCOUNT_PROFILE_ERRORS:
                # Fixed messages: the hub body is never echoed.
                message = ACCOUNT_PROFILE_ERRORS[response.status]
                if method == 'GET' and response.status == 429:
                    message = 'Account hub is rate limiting this worker. Try again shortly.'
                raise HTTPException(response.status, message)
            if response.status == 429:
                detail = 'Account hub is rate limiting this worker'
            if suffix == 'push':
                error_code = _push_error(response)
            raise ValueError(f'hub answered HTTP {response.status}')
        raw = response.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError('Oversize hub response')
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError('Invalid hub response')
        if suffix in _AUTHORIZING_SUFFIXES or (suffix == 'status' and result.get('active') is True):
            # One worker binding, bounded cache, no identity/provider secrets.
            if len(_recent_authorization) >= 16:
                _recent_authorization.clear()
            _recent_authorization[_authorization_key(binding)] = time.monotonic()
        return result
    except HTTPException:
        raise
    except Exception as exc:
        # The reason is the exception class plus its own message (socket, TLS,
        # JSON, or the status line above); hub bodies and credentials never
        # appear in it.
        if suffix == 'push':
            logger.debug('Account hub push failed (%s)', type(exc).__name__)
        else:
            logger.warning('Account hub %s %s failed: %s: %s', method, suffix, type(exc).__name__, exc)
        if status == 503 and wait:
            detail = 'Account hub is paused'
        raise HubResponseError(detail, status, wait, hub_error=error_code) from None
    finally:
        if conn:
            conn.close()


def worker_link_call(action, body):
    """Only the two product-owned bootstrap routes may be called before binding."""
    if action not in ('start', 'poll'):
        raise ValueError('Invalid worker linking action')
    conn = None
    try:
        origin = trusted_origin(configured_origin())
        conn = _PinnedHTTPS(urlsplit(origin).hostname, timeout=8, context=ssl.create_default_context())
        conn.request('POST', '/v1/worker-links/' + action, body=json.dumps(body),
                     headers={'Content-Type': 'application/json', 'Accept': 'application/json'})
        response = conn.getresponse()
        raw = response.read(16385)
        if response.status != 200 or len(raw) > 16384:
            raise ValueError('Link unavailable')
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError('Invalid response')
        return result
    except Exception:
        raise HTTPException(503, 'Account connection unavailable. Try again shortly.') from None
    finally:
        if conn:
            conn.close()


def require_active(owner, *, fresh=False):
    """Hub check for a device, at most one live call per verify TTL.

    ``fresh`` is for a sign-in or re-pairing that exchanges a credential: it
    asks the hub now instead of answering from anything remembered (a
    confirmation or a refusal) or joining a check that started before it. Its
    answer replaces whatever an older, slower check reports later.

    None means a legacy/direct-paired credential. The local binding is checked
    on every call. The hub is asked again once the remembered verdict is older
    than ``mobile_account_hub_verify_ttl_seconds``; if the hub is unreachable
    or rate limiting, a verdict younger than
    ``mobile_account_hub_grace_seconds`` keeps the device authorized. A
    revoked answer, or an outage with no verdict to lean on, fails as before.
    """
    if owner is None:
        return
    binding = store.get_binding()
    if not binding or not binding['active'] or owner['server_id'] != binding['server_id']:
        raise HTTPException(status_code=401, detail='Account authorization revoked')
    suffix = 'devices/' + identifier(owner['hub_device_id'])
    key = _verdict_key(owner)
    age = None if fresh else _verdict_age(key)
    if age is not None and age < settings.mobile_account_hub_verify_ttl_seconds:
        return binding
    with _VERDICT_LOCK:
        confirmed_at = None if fresh else _verdicts.get(key)
        if confirmed_at is not None and time.monotonic() - confirmed_at < settings.mobile_account_hub_verify_ttl_seconds:
            return binding
        generation = _generation(key)
        ticket = 0
        failed = None if fresh else _failures.get(key)
        flight_key = (generation, _display_identity(binding), key)
        future = None if fresh else _verification_flights.get(flight_key)
        leader = False
        if fresh:
            # Own flight, not shared: later callers neither join it nor lose
            # a flight registered by someone else when it finishes.
            leader = True
            future = Future()
            flight_key = None
            ticket = _open_check(key)
        elif failed is not None and time.monotonic() - failed[0] < settings.mobile_account_hub_verify_ttl_seconds:
            # The hub answered this device within the TTL without confirming
            # it: give the same answer (grace still applies below) unasked.
            future = Future()
            future.set_exception(_replay(failed[1]))
        elif future is None:
            leader = True
            future = Future()
            _verification_flights[flight_key] = future
            ticket = _open_check(key)
    try:
        if leader:
            try:
                try:
                    result = call(binding, 'GET', suffix)
                except HTTPException as exc:
                    # The hub refuses a revoked device with 403 (signed out,
                    # removed, account recovered) and a revoked worker link
                    # with 401. ``call`` reports both as a 503 "unavailable";
                    # read as an outage they kept that device's sessions
                    # failing 503 forever, never signed out.
                    if hub_status(exc) in (401, 403):
                        refused = HTTPException(status_code=401, detail='Account authorization revoked')
                        _remember_refusal(key, generation, ticket, refused)
                        raise refused from None
                    _remember_failure(key, generation, ticket, exc)
                    raise
                if (result.get('active') is not True or result.get('account_id') != owner['account_id']
                        or result.get('device_id') != owner['hub_device_id']):
                    refused = HTTPException(status_code=401, detail='Account authorization revoked')
                    _remember_refusal(key, generation, ticket, refused)
                    raise refused
                if _display_identity(store.get_binding()) != _display_identity(binding):
                    raise HTTPException(status_code=401, detail='Account authorization revoked')
                with _VERDICT_LOCK:
                    if generation != _generation(key):
                        raise HTTPException(status_code=401, detail='Account authorization revoked')
                    # One timestamp for the entire flight; waiters never extend
                    # the existing verification TTL or outage grace window.
                    # A later-started check already wrote: this answer is
                    # still this caller's, but it must not replace that one.
                    if _may_write(key, ticket):
                        _verdicts[key] = time.monotonic()
                        _failures.pop(key, None)
                        if len(_verdicts) > _VERDICT_CAP:
                            oldest = min(_verdicts, key=_verdicts.get)
                            _verdicts.pop(oldest, None)
                future.set_result(None)
            except BaseException as exc:  # noqa: BLE001 - release waiters even if the leader is interrupted
                future.set_exception(exc)
            finally:
                with _VERDICT_LOCK:
                    _verification_flights.pop(flight_key, None)
                    _close_check(key)
        future.result(timeout=30)
    except (HTTPException, TimeoutError) as exc:
        failure = exc if isinstance(exc, HTTPException) else HTTPException(status_code=503, detail='Account authorization unavailable')
        if generation != _generation(key) or _display_identity(store.get_binding()) != _display_identity(binding):
            raise HTTPException(status_code=401, detail='Account authorization revoked') from exc
        age = _verdict_age(key)
        if failure.status_code >= 500 and age is not None and age < settings.mobile_account_hub_grace_seconds:
            logger.warning('%s; keeping device %s authorized on a verdict %.0fs old',
                           failure.detail, owner['hub_device_id'], age)
            return binding
        raise failure
    if generation != _generation(key) or _display_identity(store.get_binding()) != _display_identity(binding):
        raise HTTPException(status_code=401, detail='Account authorization revoked')
    return binding


def mobile_hub_ownership(device):
    """Live-checked ownership dict or None for direct pairing. device is DB row."""
    owner = store.ownership(device['device_id'])
    require_worker_confirmation(owner)
    require_active(owner)
    return owner


def require_worker_confirmation(owner):
    if owner is not None:
        decision = store.confirmation(owner)
        if decision == 'denied':
            raise HTTPException(status_code=403, detail='This device was denied by the worker owner')
        if decision != 'approved':
            binding = store.get_binding()
            if binding and binding.get('linked_by') == 'managed:' + settings.effective_instance_id:
                binding = require_active(owner)
                try:
                    store.confirm_device(owner, True, account_binding=binding)
                    return
                except ValueError as exc:
                    raise HTTPException(status_code=403, detail=str(exc)) from None
            raise HTTPException(status_code=403, detail='Confirm this device on the worker before connecting')


def check_paired_client(client):
    """Validate the device live and derive this installation owner's authority.

    A verified account device on this installation's managed binding needs no
    separate owner approval. Local denials and credential revocation still win.
    Direct/controller-linked connections do not delegate administration.
    """
    from datetime import datetime, timezone

    from app.core.device_keys import key_expiry
    from app.db.mobile import get_mobile_device

    owner = store.ownership(paired_client_id=client['id'])
    if owner is None:
        # Direct-paired phones cannot keep using a derived web/native session
        # after the originating key expires or its mobile record is removed.
        device = get_mobile_device(client.get('device_id'))
        if device:
            if (device.get('revoked_at') or device.get('paired_client_id') != client['id']
                    or key_expiry(device) <= datetime.now(timezone.utc)):
                raise HTTPException(status_code=401, detail='Mobile authorization expired or revoked')
        elif client.get('client_type') == 'mobile':
            raise HTTPException(status_code=401, detail='Mobile authorization revoked')
        return False
    require_worker_confirmation(owner)
    device = get_mobile_device(owner['device_id'])
    if (not device or device.get('revoked_at') or device.get('paired_client_id') != client['id']
            or owner['paired_client_id'] != client['id']
            or device.get('device_id') != owner['device_id']
            or owner['device_id'] != client.get('device_id')
            or not store.valid_device_identity(owner)):
        raise HTTPException(status_code=401, detail='Mobile authorization revoked')
    if key_expiry(device) <= datetime.now(timezone.utc):
        raise HTTPException(status_code=401, detail='Mobile authorization expired')
    binding = require_active(owner)
    from app.core.config import settings
    return (binding['linked_by'] == 'managed:' + settings.effective_instance_id
            and 'controller' in (client.get('scopes') or [])
            and 'web:session' in (device.get('scopes') or []))


def _authorization_key(binding):
    return tuple(binding.get(key) for key in ('hub_url', 'server_id', 'encrypted_secret'))


def recently_authorized(binding, *, max_age=AUTHORIZATION_REUSE_SECONDS):
    import time
    return time.monotonic() - _recent_authorization.get(_authorization_key(binding), float('-inf')) < max_age

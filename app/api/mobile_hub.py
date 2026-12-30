"""Explicit controller linking and public one-time account enrollment."""
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated
from fastapi import APIRouter, HTTPException, Request, Depends
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, SecretStr
from app.core.models import DeviceInfo, MobileDeviceRegisterResponse
from app.core import account_hub, pairing
from app.core.encryption import encrypt_value, decrypt_value
from app.db import mobile_hub as store
from app.api.pairing import _ExchangeRateLimiter
from app.api.auth import require_admin


class _HubRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()
        async def wrapped(request):
            try:
                return await handler(request)
            except HTTPException as exc:
                return JSONResponse({'error': str(exc.detail)}, status_code=exc.status_code,
                                    headers={'Cache-Control': 'no-store'})
            except RequestValidationError:
                return JSONResponse({'error': 'Invalid request'}, status_code=422)
        return wrapped


router = APIRouter(prefix='/hub', tags=['Mobile account hub'], route_class=_HubRoute)
_limiter = _ExchangeRateLimiter(limit=30)


def require_worker_approver(request: Request):
    from app.api.auth import (
        get_api_key,
        get_paired_client_from_token,
        get_session_token,
    )
    from app.core import owner_auth, preview_access
    preview_access.enforce_limits(request)
    cookie, bearer = get_session_token(request), get_api_key(request)
    candidate = bearer or cookie
    if candidate:
        if owner_auth.owner_session(request, candidate):
            if not bearer and request.method not in ('GET', 'HEAD', 'OPTIONS'):
                owner_auth.same_origin(request)
            return 'local-owner'
        client = get_paired_client_from_token(candidate, touch=False)
        if client and client.get('account_owner_admin') is True:
            if not bearer and request.method not in ('GET', 'HEAD', 'OPTIONS'):
                owner_auth.same_origin(request)
            return client['id']
        raise HTTPException(403, 'A worker-authenticated owner must confirm this device')
    if owner_auth.loopback_request(request) and owner_auth.local_access(request):
        if request.method not in ('GET', 'HEAD', 'OPTIONS'):
            owner_auth.same_origin(request)
        return 'local-owner'
    if owner_auth.local_access(request):
        raise HTTPException(403, 'Trusted LAN let this browser in without a sign-in. Turn it off in Settings > Security, '
                                 'sign in with the owner password, then try again')
    raise HTTPException(403, 'Sign in to the local worker or use an already-confirmed owner device')


class DeviceConfirmation(BaseModel):
    paired_client_id: str = Field(min_length=1, max_length=128)
    mobile_record_id: str = Field(min_length=1, max_length=128)
    # The code of the request the owner looked at. An approval needs it.
    match_code: str | None = Field(default=None, max_length=16)
    approved: bool


@router.get('/devices/confirmations')
def device_confirmations(_owner: Annotated[str, Depends(require_worker_approver)]):
    from fastapi.encoders import jsonable_encoder
    from app.core import browser_signin
    browser_signin.expire()
    return JSONResponse(jsonable_encoder(store.list_confirmations()), headers={'Cache-Control': 'no-store'})


@router.post('/devices/{device_id}/confirmation')
def confirm_device(device_id: str, body: DeviceConfirmation, _owner: Annotated[str, Depends(require_worker_approver)]):
    owner = store.ownership(device_id)
    binding = store.get_binding()
    if (not owner or not binding or not binding['active']
            or owner['server_id'] != binding['server_id']
            or owner['paired_client_id'] != body.paired_client_id):
        raise HTTPException(409, 'Device authorization changed')
    # A manual approval also requires an active account/device binding.
    if body.approved:
        account_hub.require_active(owner)
    try:
        from app.core import browser_signin
        from app.db import browser_signins
        if body.approved and browser_signin.needs_password():
            raise ValueError(browser_signin.APPROVE_PASSWORD_FIRST)
        decision = store.confirm_device(owner, body.approved, mobile_record_id=body.mobile_record_id,
                                        match_code=body.match_code or '')
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    if decision == 'denied':
        # Its open sockets close now, and a browser is revoked for good.
        from app.api.ws_key_watch import close_paired_client_sockets
        close_paired_client_sockets(owner['paired_client_id'])
        if browser_signins.account_browser(device_id=device_id):
            browser_signin.end_access(owner)
    return JSONResponse({'confirmation': decision}, headers={'Cache-Control': 'no-store'})


class ManagedLinkRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)


@router.get('/connection')
def connection_status(_admin=Depends(require_admin)):
    from app.core import managed_connection
    return _connection_response(managed_connection.status())


def _connection_response(result):
    from app.core.owner_auth import claim_url
    code = result.get('code')
    result['authorization_url'] = claim_url(code)
    result['signup_url'] = claim_url(code, 'signup')
    result['qr_svg'] = pairing.render_qr_svg('aishuffle://worker/link#code=' + code) if code else None
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


class UsernameUpdate(BaseModel):
    username: str = Field(min_length=1, max_length=64)


def _active_binding():
    binding = store.get_binding()
    if not binding:
        raise HTTPException(409, 'Sign in to a Shuffle account first')
    if not binding['active']:
        raise HTTPException(503, 'Your account is linked. Waiting for this worker to finish connecting to the account service.')
    return binding


@router.get('/account')
def account_profile(_admin=Depends(require_admin)):
    """Account inventory, scoped by the hub to this worker's owning account.

    Only display metadata is returned for workers, phones and browsers, never
    their credentials or sessions. Local owner access is required.
    """
    binding = _active_binding()
    return JSONResponse(_profile(account_hub.call(binding, 'GET', 'account'), binding['server_id']), headers={'Cache-Control': 'no-store'})


@router.get('/account/display')
def account_display(_admin=Depends(require_admin)):
    return JSONResponse(account_hub.account_display(_active_binding()),
                        headers={'Cache-Control': 'no-store'})


@router.delete('/account/{kind}/{registration_id}')
def revoke_account_registration(kind: str, registration_id: str, _admin=Depends(require_admin)):
    if kind not in ('servers', 'devices'):
        raise HTTPException(404, 'Unknown account registration type')
    try:
        account_hub.identifier(registration_id)
    except ValueError:
        raise HTTPException(400, 'Invalid account registration')
    binding = _active_binding()
    if kind == 'servers' and registration_id == binding['server_id']:
        raise HTTPException(409, 'Use Sign out to disconnect this worker')
    try:
        result = account_hub.call(binding, 'DELETE', f'account/{kind}/{registration_id}')
    except HTTPException as exc:
        if exc.status_code != 401:
            raise
        # Older hubs route unknown worker endpoints through consumer-session
        # auth and return 401 even though the worker credential is still valid.
        # Probe a known read-only endpoint; never retry the destructive request.
        account_hub.call(binding, 'GET', 'account')
        raise HTTPException(503, 'The account service needs an update before it can revoke devices. This worker is still signed in.') from exc
    if result.get('ok') is not True:
        raise HTTPException(503, 'Account revocation was not confirmed')
    if kind == 'devices':
        account_hub.reset_verification_cache()
    return JSONResponse({'ok': True, 'cleanup_pending': result.get('cleanup_pending') is True},
                        headers={'Cache-Control': 'no-store'})


@router.patch('/account')
def update_account_username(body: UsernameUpdate, _admin=Depends(require_admin)):
    username = body.username.strip().lower()
    if not account_hub.USERNAME_PATTERN.fullmatch(username):
        raise HTTPException(400, account_hub.USERNAME_HINT)
    binding = _active_binding()
    try:
        result = account_hub.call(binding, 'PATCH', 'account', {'username': username})
    finally:
        # A timeout may still have applied the rename at the hub.
        account_hub.reset_display_cache()
    return JSONResponse(_profile(result, binding['server_id']), headers={'Cache-Control': 'no-store'})


def _profile(result, server_id=None):
    account = result.get('account') if isinstance(result, dict) else None
    if not isinstance(account, dict) or not isinstance(account.get('username'), str):
        raise HTTPException(503, 'Account profile unavailable')
    servers = []
    for item in result.get('servers') or []:
        if not isinstance(item, dict):
            continue
        try:
            worker_id = account_hub.identifier(item.get('id'))
        except ValueError:
            continue
        servers.append({'id': worker_id, 'name': str(item.get('name') or '')[:80], 'url': item.get('url') if isinstance(item.get('url'), str) else None,
                        'current': bool(item.get('current'))})
    profile = {'account': {'id': account.get('id'), 'username': account['username'],
                           'profile_complete': bool(account.get('profile_complete'))},
               'servers': servers}
    # Absence means an older hub, not that the account has no phones/browsers.
    if isinstance(result.get('devices'), list):
        from app.db.browser_signins import waiting
        requests = waiting()  # Listed as requests, not as devices.
        devices = []
        for item in result['devices']:
            if not isinstance(item, dict):
                continue
            try:
                device_id = account_hub.identifier(item.get('id'))
            except ValueError:
                continue
            if server_id and store.local_device_id(server_id, device_id) in requests:
                continue
            devices.append({'id': device_id, 'name': str(item.get('name') or '')[:80],
                            'platform': str(item.get('platform') or '')[:32]})
            if server_id:
                devices[-1]['local_device_id'] = store.local_device_id(server_id, device_id)
        profile['devices'] = devices
    return profile


@router.get('/endpoint')
def endpoint_identity(request: Request):
    # Public, non-secret identity used to check the assigned route. Never returns
    # an account, device, connector token, or administrator credential.
    binding = store.get_binding()
    if not binding or not binding['active']:
        raise HTTPException(404, 'Worker connection unavailable')
    return JSONResponse({'server_id': binding['server_id'], 'ready': True,
                         'account_repair': 'scoped-v1',
                         'protected_ingress': request.scope.get('shuffle.ingress') == 'remote'},
                        headers={'Cache-Control': 'no-store'})


@router.get('/ingress')
def protected_ingress(request: Request):
    """Non-secret proof that the managed connector's separate socket is live."""
    from app.core.config import settings
    return JSONResponse({'instance_id': settings.effective_instance_id,
                         'protected_ingress': request.scope.get('shuffle.ingress') == 'remote'},
                        headers={'Cache-Control': 'no-store'})


@router.post('/connection')
def connect_account(body: ManagedLinkRequest, _admin=Depends(require_admin)):
    from app.core import managed_connection
    if any(ord(c) < 32 or ord(c) == 127 for c in body.name):
        raise HTTPException(400, 'Invalid worker name')
    return _connection_response(managed_connection.begin(body.name.strip()))


@router.delete('/connection')
async def disconnect_account(_admin=Depends(require_admin)):
    from app.core import managed_connection
    try:
        return _connection_response(await managed_connection.disconnect())
    finally:
        account_hub.reset_display_cache()


class LinkRequest(BaseModel):
    hub_url: str = Field(min_length=1, max_length=2048)
    server_id: str = Field(pattern=r'^[a-f0-9-]{36}$')
    server_secret: SecretStr = Field(min_length=64, max_length=64)


class EnrollRequest(BaseModel):
    ticket: SecretStr = Field(min_length=1, max_length=128)
    device_info: DeviceInfo
    # Per-worker secret of this app installation (HMAC of an install secret
    # with the server id). Lets the same installation renew its entry on a
    # later account sign-in instead of piling up a new one. Older apps omit it.
    install_proof: SecretStr | None = Field(default=None, min_length=43, max_length=128)


@router.post('/link')
def link(body: LinkRequest, request: Request):
    # Local import avoids mobile -> hub router -> mobile circular initialization.
    from app.api.mobile import get_device_with_scope
    device = get_device_with_scope(request, 'controller')
    if not device.get('paired_client_id'):
        raise HTTPException(403, 'Explicit controller pairing required')
    # Account-enrolled devices must never bootstrap or change the trust root.
    if store.ownership(device['device_id']) is not None:
        raise HTTPException(403, 'Use an explicitly paired controller to link')
    _limiter.check('link')
    try:
        origin = account_hub.trusted_origin(body.hub_url)
        server_id = account_hub.identifier(body.server_id)
    except ValueError:
        raise HTTPException(400, 'Hub must match the administrator-selected HTTPS origin') from None
    secret = body.server_secret.get_secret_value()
    try:
        encrypted = encrypt_value(secret)
        binding = store.bind(origin, server_id, encrypted, device['paired_client_id'])
        if (binding['hub_url'] != origin or binding['server_id'] != server_id
                or binding['linked_by'] != device['paired_client_id']
                or not secrets.compare_digest(decrypt_value(binding['encrypted_secret']), secret)):
            raise HTTPException(409, 'Server already bound to a different authorization')
    except (RuntimeError, ValueError):
        raise HTTPException(503, 'Server encryption unavailable') from None
    # Persist first, activate second. On a lost response only this same controller
    # and exact binding can retry. Never roll back into a mutable trust root.
    if account_hub.call(binding, 'POST', 'activate', {}).get('ok') is not True:
        raise HTTPException(503, 'Hub activation unavailable')
    store.activate(server_id)
    return {'ok': True}


@router.post('/enroll', response_model=MobileDeviceRegisterResponse)
def enroll(body: EnrollRequest):
    _limiter.check('enroll')
    binding = store.get_binding()
    if not binding or not binding['active']:
        raise HTTPException(403, 'Server has not been linked to an account hub')
    identity = account_hub.call(binding, 'POST', 'exchange', {'ticket': body.ticket.get_secret_value()})
    try:
        account_hub.identifier(identity.get('account_id'))
        account_hub.identifier(identity.get('device_id'))
        if identity['device_id'] != body.device_info.device_id:
            raise ValueError('Device mismatch')
        if not isinstance(identity.get('device_name'), str) or not 1 <= len(identity['device_name']) <= 100:
            raise ValueError('Invalid device name')
    except ValueError:
        raise HTTPException(403, 'Ticket identity does not match this installation') from None
    identity['server_id'] = binding['server_id']
    # A ticket the hub just exchanged is a new sign-in: ask the hub now, not a
    # refusal remembered from before it (#1424).
    account_hub.require_active({'server_id': binding['server_id'],
                                'account_id': identity['account_id'], 'hub_device_id': identity['device_id']},
                               fresh=True)
    key = 'aim_' + secrets.token_urlsafe(32)
    from app.core.device_keys import KEY_LIFETIME_DAYS
    expires = datetime.now(timezone.utc) + timedelta(days=KEY_LIFETIME_DAYS)
    scopes = list(pairing.DEFAULT_MOBILE_SCOPES)
    proof = body.install_proof.get_secret_value() if body.install_proof else None
    try:
        device_id = store.enroll(identity, body.device_info, hashlib.sha256(key.encode()).hexdigest(), expires, scopes,
                                 scoped=True, install_proof_hash=hashlib.sha256(proof.encode()).hexdigest() if proof else None)
    except ValueError:
        raise HTTPException(409, 'Device already authorized; use a fresh installation identity') from None
    except Exception:
        # Includes uniqueness races: never leak database statements or key hashes.
        raise HTTPException(409, 'Device enrollment unavailable; obtain a new ticket') from None
    owner = store.ownership(device_id)
    if owner:
        # A renewal replaced the key: sockets opened with the old one close now.
        from app.api.ws_key_watch import close_paired_client_sockets
        close_paired_client_sockets(owner['paired_client_id'])
    # Android keeps its account identity on the wire; rows and credentials are
    # distinct per worker even when both workers share the same database.
    return JSONResponse({'api_key': key, 'device_id': identity['device_id'],
                         'expires_at': expires.isoformat(), 'scopes': scopes,
                         'confirmation': store.confirmation(owner) if owner else 'pending'},
                        headers={'Cache-Control': 'no-store'})

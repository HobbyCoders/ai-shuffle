"""Sign a browser in as the owner at the worker's remote access address.

Public routes: the caller is not signed in yet. All of them answer only at the
managed HTTPS address and only to a page of this worker (exact Origin). See
``app.core.browser_signin`` for the two proofs a session needs.
"""
import logging
import unicodedata
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.api.pairing import _ExchangeRateLimiter
from app.core import audit_service, browser_signin
from app.core.request_identity import get_client_ip
from app.db.async_database import run_sync

logger = logging.getLogger(__name__)
router = APIRouter(prefix='/api/v1/auth/browser', tags=['Authentication'])

_TOO_MANY = 'Too many sign-in attempts. Wait a minute and try again.'
_starts = _ExchangeRateLimiter(limit=6, message=_TOO_MANY)
_polls = _ExchangeRateLimiter(limit=90, message=_TOO_MANY)
_completions = _ExchangeRateLimiter(limit=6, message=_TOO_MANY)
# Strangers can reach these routes. The account service allows this worker 120
# calls a minute, which its phones and browsers also need, so everything here
# together may use only a part of them. Opening a sign-in and finishing one are
# counted apart, so opened sign-ins do not use up the room to finish one.
_all_starts = _ExchangeRateLimiter(limit=20, message=_TOO_MANY)
_all_completions = _ExchangeRateLimiter(limit=20, message=_TOO_MANY)


class BrowserPoll(BaseModel):
    model_config = ConfigDict(extra='forbid')
    completion_secret: Optional[str] = Field(default=None, pattern=r'^[A-Za-z0-9_-]{43}$')


def _set_proof(response, proof, expires_at):
    seconds = int((datetime.fromisoformat(expires_at) - datetime.now(timezone.utc)).total_seconds())
    response.set_cookie(browser_signin.COOKIE, proof, httponly=True, secure=True, samesite='strict',
                        path='/', max_age=max(1, seconds))


def _clear_proof(response):
    response.delete_cookie(browser_signin.COOKIE, path='/', secure=True, httponly=True, samesite='strict')


@router.post('/start')
async def start(request: Request, response: Response):
    origin = await run_sync(browser_signin.require_remote_origin, request)
    client_ip = get_client_ip(request)
    _starts.check(client_ip)
    _all_starts.check('all')
    proof, reply = await run_sync(
        browser_signin.start, origin, browser_signin.describe_browser(request.headers.get('user-agent')),
        client_ip, request.cookies.get(browser_signin.COOKIE))
    _set_proof(response, proof, reply['expires_at'])
    response.headers['Cache-Control'] = 'no-store'
    return reply


@router.post('/poll')
async def poll(body: BrowserPoll, request: Request, response: Response):
    await run_sync(browser_signin.require_remote_origin, request)
    client_ip = get_client_ip(request)
    _polls.check(client_ip)
    proof = request.cookies.get(browser_signin.COOKIE)
    # Without an open sign-in no completion reaches the account service.
    if body.completion_secret and await run_sync(browser_signin.finishing, proof):
        _completions.check(client_ip)
        _all_completions.check('all')
    reply, session = await run_sync(browser_signin.poll, proof, body.completion_secret)
    response.headers['Cache-Control'] = 'no-store'
    if session:
        token, expires, account_id = session
        response.set_cookie('session', token, httponly=True, secure=True, samesite='strict', path='/',
                            max_age=int((expires - datetime.now(timezone.utc)).total_seconds()))
        await run_sync(lambda: audit_service.log_event(
            audit_service.AuditEventType.LOGIN_SUCCESS, request=request, user_id=account_id,
            user_type='account', details={'method': 'account_browser'}))
    if reply['status'] == 'waiting':
        _set_proof(response, proof, reply['expires_at'])
        if reply.pop('new'):
            await tell_owner('browser', reply['browser_name'])
    elif reply['status'] != 'signing_in' and proof:
        _clear_proof(response)
    return reply


@router.post('/cancel')
async def cancel(request: Request, response: Response):
    await run_sync(browser_signin.require_remote_origin, request)
    _polls.check(get_client_ip(request))
    await run_sync(browser_signin.cancel, request.cookies.get(browser_signin.COOKIE))
    _clear_proof(response)
    response.headers['Cache-Control'] = 'no-store'
    return {'status': 'none'}


async def tell_owner(kind, name):
    """The bell of every signed-in owner. It carries no code: the owner compares
    the two codes in Settings, next to the buttons. The device chose its name,
    so that comes last, in quotes, short and on one line."""
    from app.services.notification_service import emit_notification
    await emit_notification(
        'admin', severity='warning', category='browser_sign_in', title=f'A {kind} wants to sign in',
        message=f'A {kind} signed in with your HobbyCoders account and waits for your approval. '
                'Allow it in Settings > Devices only if you started this. '
                f'It calls itself "{_quoted(name)}".')


def _quoted(name, limit=40):
    text = ''.join(' ' if c.isspace() else c for c in name
                   if c.isspace() or not (c in '"“”„«»' or unicodedata.category(c).startswith('C')))
    text = ' '.join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'

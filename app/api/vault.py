"""Owner-only UI for Chat resource access. Never exposed as an agent tool.

A session mirrored from another device keeps its grants, requests and saved
connections on that device. These endpoints forward such a session's access
operations to it over the authenticated worker network (see
``app.network.vault_routing``) and keep nothing here.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from app.api.auth import require_admin
from app.api.sessions_helpers import require_session
from app.core.vault_access import (
    AccessDenied, GrantInput, GrantSubmission, SavedConnectionEdit, broker, grant_failure, vault_owner,
)
from app.db.async_database import run_sync
from app.network import vault_routing as routing
from app.network import control



class VaultRoute(APIRoute):
    """A body the framework rejects is answered without repeating it.

    FastAPI's own 422 quotes the rejected input, which here can be a password,
    a key or a token (a body that is not a JSON object never reaches the
    handlers' manual validation).
    """

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def plain_validation(request):
            try:
                return await handler(request)
            except RequestValidationError:
                raise HTTPException(422, "Invalid Vault request. Send the fields as one JSON object.") from None

        return plain_validation


router = APIRouter(prefix="/api/v1/vault/sessions", tags=["Vault"], route_class=VaultRoute)
# The owner's saved sign-ins with no chat open (Settings > Vault).
entries_router = APIRouter(prefix="/api/v1/vault/entries", tags=["Vault"], route_class=VaultRoute)
logger = logging.getLogger(__name__)

UNSUPPORTED_OWNER = "Unknown control action"

_WHERE = ("in the desktop app window, in the Android app signed in to the worker's HobbyCoders account, or in "
          "any browser at this worker's remote access address (Settings > Devices > Shuffle account), signed in "
          "with that account, or at an HTTPS address served by an explicitly trusted reverse proxy.")
INSECURE_TRANSPORT = "The Vault is not available on this connection. Open this chat " + _WHERE
INSECURE_SETTINGS = "The Vault is not available on this connection. Open Settings " + _WHERE


def private_transport(request: Request, message: str = INSECURE_TRANSPORT) -> None:
    """Private inputs need a transport the worker itself can vouch for.

    Accepted: the local listener from loopback (with the desktop's per-launch
    token when the desktop started the worker), a TLS socket, or the managed
    remote listener, whose ``shuffle.forwarded_https`` flag is derived from the
    accepting socket in app.serve. The local listener can also accept an HTTPS
    assertion from an explicitly configured direct reverse proxy, via a
    separate socket-derived flag. A browser tab on localhost beside the desktop
    app, plain HTTP from the LAN and untrusted forwarded-proto headers are
    refused. None of these transport checks confer owner authority.
    """
    from app.core.owner_auth import loopback_request
    if (request.url.scheme != "https"
            and request.scope.get("shuffle.forwarded_https") is not True
            and request.scope.get("shuffle.trusted_proxy_https") is not True
            and not loopback_request(request)):
        raise HTTPException(403, message)
    if getattr(request.state, "preview_grant", None) is not None:
        raise HTTPException(403, "Preview access cannot manage private connections.")


async def checked(request: Request, session_id: str) -> dict:
    """The session row, after the transport check. See ``private_transport``."""
    private_transport(request)
    return await require_session(request, session_id)


async def owning_device(row) -> str | None:
    """The device that runs this session when it is only a mirror here, else None."""
    return await run_sync(control.owner_of, row) if isinstance(row, dict) else None


async def forward(owner: str, session_id: str, operation: str, payload: dict | None = None, *,
                  secure: bool = False, timeout: float | None = None) -> dict:
    try:
        return await routing.forward(owner, session_id, operation, payload, secure=secure, timeout=timeout)
    except control.InsecureRoute:
        raise HTTPException(409, routing.INSECURE_INPUTS) from None
    except control.RunnerUnreachable:  # maybe-applied: ops are keyed by id, a repeat is refused or the same
        raise HTTPException(503, "The device that runs this conversation is unreachable. Its Vault "
                            "stays on that device; try again when it is online.") from None
    except control.ControlRefused as exc:
        if str(exc) == UNSUPPORTED_OWNER:
            raise HTTPException(409, "Update the device that runs this conversation to manage its Vault "
                                "from here.") from None
        raise HTTPException(409, str(exc)) from None


@router.get("/{session_id}")
async def snapshot(session_id: str, request: Request, token: str = Depends(require_admin)):
    row = await checked(request, session_id)
    owner = await owning_device(row)
    if owner is not None:
        try:
            return await routing.forward(owner, session_id, "snapshot")
        except control.RunnerUnreachable:  # maybe-applied: a read
            # Nothing can be approved from here while the owner is away.
            return dict(routing.EMPTY_SNAPSHOT)
        except control.ControlRefused as exc:
            if str(exc) == UNSUPPORTED_OWNER:
                return dict(routing.EMPTY_SNAPSHOT)
            raise HTTPException(409, str(exc)) from None
    try:
        return await broker.snapshot(session_id, row)
    except AccessDenied as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/{session_id}/requests/{request_id}")
async def grant(session_id: str, request_id: str, request: Request, body: dict, token: str = Depends(require_admin)):
    row = await checked(request, session_id)
    # Validate manually so a Pydantic error never echoes supplied SSH secrets.
    try:
        spec = GrantSubmission.model_validate(body)
    except ValueError:
        raise HTTPException(422, "Invalid access request. Check the fields and duration.") from None
    owner = await owning_device(row)
    if owner is not None:
        # Relayed in memory only; private inputs go to the owner over HTTPS or not at all.
        result = await forward(owner, session_id, "grant", {"request_id": request_id, "submission": body},
                               secure=routing.carries_secret(spec), timeout=routing.GRANT_TIMEOUT)
        if "grant_error" in result:
            error = result["grant_error"]
            raise HTTPException(error["status"], error["detail"])
        return result
    try:
        return await broker.fulfill(session_id, request_id, spec)
    except Exception as exc:  # noqa: BLE001 — never echo private inputs from any failure
        status, message = grant_failure(exc)
        raise HTTPException(status, message) from None


@router.delete("/{session_id}/saved/{connection_id}")
async def forget_connection(session_id: str, connection_id: str, request: Request, token: str = Depends(require_admin)):
    row = await checked(request, session_id)
    owner = await owning_device(row)
    if owner is not None:
        return await forward(owner, session_id, "forget", {"connection_id": connection_id})
    try:
        await broker.forget(session_id, connection_id)
        return {"deleted": True}
    except AccessDenied as exc:
        raise HTTPException(409, str(exc)) from None


@router.patch("/{session_id}/saved/{connection_id}")
async def edit_connection(session_id: str, connection_id: str, request: Request, body: dict,
                          token: str = Depends(require_admin)):
    row = await checked(request, session_id)
    # Validate manually so a Pydantic error never echoes a supplied secret.
    try:
        edit = SavedConnectionEdit.model_validate(body)
    except ValueError:
        raise HTTPException(422, "That change to the sign-in is not valid. Check the fields.") from None
    owner = await owning_device(row)
    if owner is not None:
        # Relayed in memory only; a new secret goes to the owner over HTTPS or not at all.
        return await forward(owner, session_id, "edit", {"connection_id": connection_id, "changes": body},
                             secure=routing.edit_carries_secret(edit))
    try:
        return await broker.edit_saved(session_id, connection_id, edit)
    except AccessDenied as exc:
        raise HTTPException(400, str(exc)) from None


@router.delete("/{session_id}/requests/{request_id}")
async def decline(session_id: str, request_id: str, request: Request, token: str = Depends(require_admin)):
    row = await checked(request, session_id)
    owner = await owning_device(row)
    if owner is not None:
        return await forward(owner, session_id, "decline", {"request_id": request_id})
    try:
        await broker.decline(session_id, request_id)
        return {"declined": True}
    except AccessDenied as exc:
        raise HTTPException(409, str(exc)) from None


@router.delete("/{session_id}/grants/{grant_id}")
async def revoke(session_id: str, grant_id: str, request: Request, token: str = Depends(require_admin)):
    row = await checked(request, session_id)
    owner = await owning_device(row)
    if owner is not None:
        return await forward(owner, session_id, "revoke", {"grant_id": grant_id})
    try:
        # The owner check refuses a session this worker no longer runs.
        await broker.get(session_id, grant_id)
        broker.revoke(session_id, grant_id)
        return {"revoked": True}
    except AccessDenied as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/{session_id}/actions/{action_id}")
async def decide(session_id: str, action_id: str, request: Request, body: dict, token: str = Depends(require_admin)):
    row = await checked(request, session_id)
    if set(body) != {"allow"} or type(body["allow"]) is not bool:
        raise HTTPException(422, "Supply a single boolean approval decision.")
    owner = await owning_device(row)
    if owner is not None:
        return await forward(owner, session_id, "decide", {"action_id": action_id, "allow": body["allow"]})
    try:
        await broker.decide(session_id, action_id, body["allow"])
        return {"accepted": True}
    except AccessDenied as exc:
        raise HTTPException(409, str(exc)) from None


# Settings > Vault: the install owner's saved sign-ins, with no chat open.
#
# ``require_admin`` admits only the install owner (or its live-authorized
# managed owner), so the principal is always the owner's own Vault; an API
# user's entries are never listed or changed here. Every route, the listing
# included, needs the same transport as the in-chat card. Nothing is contacted
# and no access is granted: an entry is used only through a request the owner
# approves in a chat.


@entries_router.get("")
async def list_entries(request: Request, token: str = Depends(require_admin)):
    private_transport(request, INSECURE_SETTINGS)
    from app.core import encryption
    try:
        entries = await broker.entries(vault_owner())
    except AccessDenied as exc:
        raise HTTPException(409, str(exc)) from None
    return {"entries": entries, "vault_available": encryption.is_encryption_ready()}


@entries_router.post("")
async def add_entry(request: Request, body: dict, token: str = Depends(require_admin)):
    private_transport(request, INSECURE_SETTINGS)
    # Validate manually so a Pydantic error never echoes a supplied secret.
    try:
        spec = GrantInput.model_validate(body)
    except ValueError:
        raise HTTPException(422, "Invalid Vault sign-in. Check the fields.") from None
    try:
        return {"id": await broker.add_entry(vault_owner(), spec)}
    except AccessDenied as exc:
        raise HTTPException(400, str(exc)) from None


@entries_router.patch("/{entry_id}")
async def edit_entry(entry_id: str, request: Request, body: dict, token: str = Depends(require_admin)):
    private_transport(request, INSECURE_SETTINGS)
    try:
        edit = SavedConnectionEdit.model_validate(body)
    except ValueError:
        raise HTTPException(422, "Invalid Vault sign-in change. Check the fields.") from None
    try:
        return await broker.edit_entry(vault_owner(), entry_id, edit)
    except AccessDenied as exc:
        raise HTTPException(400, str(exc)) from None


@entries_router.delete("/{entry_id}")
async def remove_entry(entry_id: str, request: Request, token: str = Depends(require_admin)):
    private_transport(request, INSECURE_SETTINGS)
    try:
        return {"deleted": True, "revoked": await broker.remove_entry(vault_owner(), entry_id)}
    except AccessDenied as exc:
        raise HTTPException(409, str(exc)) from None

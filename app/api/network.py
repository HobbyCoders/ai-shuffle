"""Worker-network API: status and administration, peer sync, enrollment.

Three audiences share the ``/api/v1/network`` prefix:

- users of this worker's UI (``require_auth`` / ``require_admin``):
  status, members, conflicts, recovery key, joining another worker
- peer workers presenting a device token (``tokens.require_device``):
  ``/peer/*`` exchange, ops, snapshot, state, blob parts, ping. These carry
  only the replicated network data every active member already holds the
  keys for. ``/peer/control/*`` acts with the owner's authority on this
  worker (turns, sessions, answers, Git, settings), so it admits only another
  active worker of the account (``tokens.require_worker_device``)
- a joining worker with a pairing code (unauthenticated, rate limited):
  ``POST /join`` and ``GET /join/{id}``
- peer workers on the same LAN (``/peer/lan/*``): a mutually authenticated,
  encrypted session (``app.network.lan``) that carries the sync subset of
  ``/peer/*`` without a device token, so nothing readable crosses the LAN

A valid one-time code admits the joiner on contact; account sign-in admits
devices through the hub. Neither needs a second approval on another screen.
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field, ValidationError, field_validator

from app.api.auth import require_admin, require_auth
from app.core.request_identity import get_client_ip
from app.api.pairing import _ExchangeRateLimiter
from app.core.config import settings
from app.db import network as store
from app.db.async_database import run_sync
from app.network import catalog, catch_up, engine, enrollment, identity as identity_mod, lan, policy, recovery, runners
from app.network import tokens, transport
from app.network import endpoints as endpoints_mod
from app.network import request_metrics
from app.api.network_usage import router as usage_budget_router

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/network", tags=["Network"])
router.include_router(usage_budget_router)
_join_limiter = _ExchangeRateLimiter(limit=10, window_seconds=60)
# A peer authenticates at most a few times a minute per endpoint it tries.
_challenge_limiter = _ExchangeRateLimiter(limit=60, window_seconds=60)


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class CreateNetwork(BaseModel):
    name: Optional[str] = Field(default=None, max_length=100)
    device_name: Optional[str] = Field(default=None, max_length=100)


class RenameMember(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class DeviceDescription(BaseModel):
    device_id: Optional[str] = Field(default=None, max_length=64)
    signing_public: str = Field(min_length=40, max_length=64)
    encryption_public: str = Field(min_length=40, max_length=64)
    name: str = Field(min_length=1, max_length=100)
    platform: Optional[str] = Field(default=None, max_length=60)
    kind: str = Field(default="worker", max_length=20)
    legacy_instance_id: Optional[str] = Field(default=None, max_length=200)
    # Ed25519 signature by the device's own signing key over its identity
    # fields (see ``membership.sign_device_description``).
    proof: Optional[str] = Field(default=None, min_length=64, max_length=128)


class JoinRequest(BaseModel):
    code: str = Field(min_length=1, max_length=64)
    device: DeviceDescription
    inviter_fingerprint: Optional[str] = Field(default=None, max_length=64)


class ApproveJoin(BaseModel):
    # Kept for older clients; the one-time code (or the account) is the authorization.
    fingerprint_confirmed: bool = True


class EnrollRequest(BaseModel):
    endpoint_url: Optional[str] = Field(default=None, max_length=2048)
    code: Optional[str] = Field(default=None, max_length=64)
    inviter_fingerprint: Optional[str] = Field(default=None, max_length=64)
    link: Optional[str] = Field(default=None, max_length=4096)
    device_name: Optional[str] = Field(default=None, max_length=100)
    # An enrolled worker may leave its own network to join the invited one;
    # the account's or inviter's records win over local copies with the same id.
    replace: bool = False


class ChallengeRequest(BaseModel):
    device_id: str = Field(min_length=4, max_length=64)


class TokenRequest(BaseModel):
    device_id: str = Field(min_length=4, max_length=64)
    challenge: str = Field(min_length=16, max_length=128)
    signature: str = Field(min_length=64, max_length=128)
    endpoint: Optional[str] = Field(default=None, max_length=2048)
    bound_signature: Optional[str] = Field(default=None, max_length=128)
    token_binding_proof: Optional[str] = Field(default=None, max_length=128)
    incarnation: int = Field(default=1, ge=1)
    endpoints: List[str] = Field(default_factory=list, max_length=8)
    capabilities: Dict[str, Any] = Field(default_factory=dict)
    version: Optional[str] = Field(default=None, max_length=40)
    platform: Optional[str] = Field(default=None, max_length=40)
    name: Optional[str] = Field(default=None, max_length=100)

    # Member-advertised addresses are stored and later dialed: keep only
    # http(s) URLs with a plain host (LAN addresses are the normal case).
    @field_validator("endpoints")
    @classmethod
    def _usable_endpoints(cls, value: List[str]) -> List[str]:
        return endpoints_mod.validate_endpoints(value)


class ExchangeRequest(BaseModel):
    token_binding_proof: Optional[str] = Field(default=None, max_length=128)
    flush: bool = False
    catalog_backlog: bool = False
    watermarks: Dict[str, Dict[str, int]] = Field(default_factory=dict)
    session_ids: List[str] = Field(default_factory=list, max_length=128)
    limit: int = Field(default=500, ge=1, le=2000)
    lane: Optional[str] = None
    incarnation: Optional[int] = Field(default=None, ge=1)
    generation: Optional[int] = Field(default=None, ge=0)
    endpoints: List[str] = Field(default_factory=list, max_length=8)
    capabilities: Dict[str, Any] = Field(default_factory=dict)
    version: Optional[str] = Field(default=None, max_length=40)
    platform: Optional[str] = Field(default=None, max_length=40)

    @field_validator("endpoints")
    @classmethod
    def _usable_endpoints(cls, value: List[str]) -> List[str]:
        return endpoints_mod.validate_endpoints(value)


class OpsRequest(BaseModel):
    ops: List[Dict[str, Any]] = Field(default_factory=list, max_length=2000)


class LanHelloRequest(BaseModel):
    v: int = Field(default=lan.PROTOCOL, ge=1)
    device_id: str = Field(min_length=4, max_length=64)
    ephemeral: str = Field(min_length=40, max_length=64)


class LanSessionRequest(BaseModel):
    v: int = Field(default=lan.PROTOCOL, ge=1)
    device_id: str = Field(min_length=4, max_length=64)
    challenge: str = Field(min_length=16, max_length=128)
    signature: str = Field(min_length=64, max_length=128)
    # Nothing else: this request crosses the LAN in the clear and only the
    # transcript is signed, so the member's endpoints, capabilities, version
    # and platform arrive only in the sealed exchange (extra fields are ignored).


class AdvertisedAddresses(BaseModel):
    # Two additional aliases keep the full advertisement compatible with the
    # previous release's eight-endpoint limit (tunnel + primary + four LAN).
    addresses: List[str] = Field(max_length=2)


class LanSettings(BaseModel):
    enabled: Optional[bool] = None
    addresses: Optional[List[str]] = Field(default=None, max_length=lan.MAX_OWNER_ADDRESSES)





# ---------------------------------------------------------------------------
# Status and administration
# ---------------------------------------------------------------------------

def _status(owner: bool = False) -> dict:
    """Network status. ``owner`` adds this worker's local skill sync report
    (skill names and file paths that never leave this machine)."""
    ctx = engine.context()
    ident = identity_mod.load()
    base = {"device": ident.public_summary(), "enrolled": ctx is not None,
            "platform": identity_mod.platform_name(), "version": settings.version,
            "revision": engine.running_revision(), "instance_id": settings.effective_instance_id}
    if ctx is None:
        base["enrollment"] = enrollment.enrollment_status()
        return base
    from app.network import handoff
    handoff.recover_revoked_transfers()
    counts = store.count_records()
    base.update({
        "handoff_transfers": handoff.transfer_recovery_status(),
        "network": ctx.summary(),
        "members": sorted((_member_view(m, ctx) for m in store.list_members()),
                          key=lambda m: (not m["is_self"], m["status"] != "active", m["name"].lower())),
        "pending_joins": enrollment.pending_joins(),
        "sync": {"records": counts, "ops": store.count_ops(), "holes": store.pending_holes(),
                 "peers": transport.link_status(), "conflicts": len(store.list_conflicts(limit=1000)),
                 "syncing": engine.applying_batch()},
        "recovery": recovery.status(),
        "hub": _hub_status(),
        "startup_sync": _startup_sync_status(),
        "blobs": _blob_status(),
    })
    if owner:
        base["prose_skills"] = _prose_skill_status()
    return base


def _prose_skill_status() -> dict | None:
    try:
        from app.network import prose_skills
        return prose_skills.status()
    except Exception:  # noqa: BLE001 - a status read must not fail the page
        logger.warning("Prose skill sync status unreadable", exc_info=True)
        return None


def _blob_status() -> dict:
    try:
        from app.network import blobs
        return blobs.blob_status()
    except Exception:  # noqa: BLE001
        return {"missing": 0, "bytes_missing": 0}


def _startup_sync_status() -> dict | None:
    from app.network import startup_sync
    return startup_sync.status()


def _hub_status() -> dict:
    try:
        from app.network import hub
        return hub.status()
    except Exception:  # noqa: BLE001
        return {"linked": False}


def _member_view(row: dict, ctx) -> dict:
    presence = engine.presence_of(row["device_id"]) or {}
    online = transport.online_devices()
    is_self = row["device_id"] == ctx.device_id
    return {
        "device_id": row["device_id"], "name": row["name"], "kind": row["kind"], "platform": row.get("platform") or presence.get("platform"),
        "status": row["status"], "generation": row["generation"], "is_self": is_self,
        "fingerprint": _fingerprint(row), "added_by": row.get("added_by"), "created_at": row.get("created_at"),
        "last_seen": row.get("last_seen"), "endpoints": endpoints_mod.peer_endpoints(row, presence),
        "capabilities": presence.get("capabilities") or row.get("capabilities") or {},
        "version": presence.get("version") or row.get("version"),
        "revision": engine.running_revision() if is_self else presence.get("source_revision"),
        "online": is_self or row["device_id"] in online,
        "legacy_instance_id": row.get("legacy_instance_id"),
        # "lan" (sealed, direct), "tunnel", "direct" (plain-http token) or None.
        "route": None if is_self else transport.route_of(row["device_id"]),
    }


def _fingerprint(row: dict) -> Optional[str]:
    from app.network import crypto
    try:
        return crypto.fingerprint(crypto.b64u_decode(row["signing_public"]))
    except Exception:  # noqa: BLE001
        return None


def _owner_request(request: Request) -> bool:
    """Whether the caller holds an owner credential; status stays open to any user."""
    try:
        require_admin(request)
        return True
    except HTTPException:
        return False


@router.get("/status")
async def network_status(_: str = Depends(require_auth), owner: bool = Depends(_owner_request)) -> dict:
    return await run_sync(_status, owner)


class AbandonTransfer(BaseModel):
    # Discard is the safe default; resuming requires an explicit owner choice.
    release_wakes: bool = False


@router.post("/handoff-transfers/{token}/abandon")
async def abandon_handoff(token: str, body: AbandonTransfer, _: str = Depends(require_admin)) -> dict:
    from app.network import handoff
    from app.core import wakeup_service

    try:
        sid, rows = await run_sync(handoff.abandon_transfer, token, release_wakes=body.release_wakes)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    for row in rows:
        wakeup_service.arm_persisted(row)
    return {"session_id": sid, "released_wakes": len(rows)}


@router.get("/policy")
async def network_policy(_: str = Depends(require_auth)) -> dict:
    return {"collections": policy.inventory(), "settings": policy.settings_policy_table()}


@router.post("/create", status_code=status.HTTP_201_CREATED)
async def create_network(body: CreateNetwork, _: str = Depends(require_admin)) -> dict:
    if engine.context() is not None:
        raise HTTPException(409, "This worker already belongs to a network")
    try:
        ctx = await run_sync(engine.create_network, body.name, device_name=body.device_name,
                             legacy_instance_id=settings.effective_instance_id)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    await run_sync(engine.publish_presence, version=settings.version)
    return {"network": ctx.summary()}


@router.get("/members")
async def list_members(_: str = Depends(require_auth)) -> dict:
    ctx = engine.context()
    if ctx is None:
        return {"members": []}
    return {"members": await run_sync(lambda: [_member_view(m, ctx) for m in store.list_members()])}


@router.patch("/members/{device_id}")
async def rename_member(device_id: str, body: RenameMember, _: str = Depends(require_admin)) -> dict:
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "Device name is required")
    ctx = engine.context()
    if ctx is None or ctx.member(device_id) is None:
        raise HTTPException(404, "Unknown device")
    row = await run_sync(store.rename_member, device_id, name)
    ctx = await run_sync(engine.load_context)
    if device_id == ctx.device_id:
        await run_sync(engine.publish_presence, version=settings.version)
    from app.network import hub
    hub.kick()
    return _member_view(row, ctx)


@router.delete("/members/{device_id}")
async def revoke_member(device_id: str, _: str = Depends(require_admin)) -> dict:
    try:
        result = await run_sync(engine.revoke_device, device_id)
    except engine.NotEnrolled as exc:
        raise HTTPException(404, str(exc)) from exc
    except KeyError:
        raise HTTPException(404, "Unknown device") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {**result, "rotate_provider_keys_recommended": True}


@router.get("/conflicts")
async def list_conflicts(_: str = Depends(require_admin)) -> dict:
    rows = await run_sync(store.list_conflicts)
    # Stored rows are redacted at write and at startup; this is the last guard.
    return {"conflicts": [{**row, "losing_record": engine.redact_secrets(row.get("losing_record"))} for row in rows]}


@router.delete("/conflicts/{conflict_id}", status_code=status.HTTP_204_NO_CONTENT)
async def dismiss_conflict(conflict_id: int, _: str = Depends(require_admin)) -> Response:
    if not await run_sync(store.delete_conflict, conflict_id):
        raise HTTPException(404, "Conflict not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/runners")
async def list_runners(_: str = Depends(require_auth)) -> dict:
    return await run_sync(runners.directory)


class OwnerAssignment(BaseModel):
    table: str = Field(pattern="^(automations|connectors)$")
    id: str = Field(min_length=1, max_length=200)
    device_id: Optional[str] = Field(default=None, max_length=64)


@router.post("/owners")
async def assign_owner(body: OwnerAssignment, _: str = Depends(require_admin)) -> dict:
    """Hand an automation or connector to a device (None leaves it inactive)."""
    from app.network import ownership
    try:
        result = await run_sync(ownership.assign, body.table, body.id, body.device_id)
        if body.table == "connectors":
            # This worker may be the one losing or gaining it; peers follow
            # when the record reaches them.
            from app.network.startup import request_connector_reconcile
            request_connector_reconcile([body.id])
        return result
    except engine.NotEnrolled as exc:
        raise HTTPException(409, str(exc)) from exc
    except KeyError:
        raise HTTPException(404, "Unknown device") from None
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


# ---------------------------------------------------------------------------
# Recovery key
# ---------------------------------------------------------------------------

@router.get("/recovery")
async def recovery_status(_: str = Depends(require_admin)) -> dict:
    return await run_sync(recovery.status)


@router.post("/recovery", status_code=status.HTTP_201_CREATED)
async def create_recovery(_: str = Depends(require_admin)) -> dict:
    try:
        return await run_sync(recovery.create)
    except (engine.NotEnrolled, recovery.RecoveryError) as exc:
        raise HTTPException(409, str(exc)) from exc


# ---------------------------------------------------------------------------
# Account (hub) device approvals
# ---------------------------------------------------------------------------

@router.get("/hub/devices")
async def hub_pending_devices(_: str = Depends(require_admin)) -> dict:
    from app.network import hub
    try:
        return {"devices": await run_sync(hub.pending_devices)}
    except hub.HubError as exc:
        raise HTTPException(503, str(exc)) from exc


@router.post("/hub/devices/{device_id}/approve")
async def hub_approve_device(device_id: str, body: ApproveJoin, _: str = Depends(require_admin)) -> dict:
    from app.network import hub
    try:
        return await run_sync(hub.approve_device, device_id, fingerprint_confirmed=body.fingerprint_confirmed)
    except hub.HubError as exc:
        raise HTTPException(400, str(exc)) from exc
    except engine.NotEnrolled as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/hub/devices/{device_id}/reject")
async def hub_reject_device(device_id: str, _: str = Depends(require_admin)) -> dict:
    from app.network import hub
    try:
        return await run_sync(hub.reject_device, device_id)
    except hub.HubError as exc:
        raise HTTPException(400, str(exc)) from exc


class AdoptAccountNetwork(BaseModel):
    device_name: Optional[str] = Field(default=None, max_length=100)


@router.post("/hub/adopt")
async def hub_adopt_account_network(body: AdoptAccountNetwork, _: str = Depends(require_admin)) -> dict:
    """Leave this worker's own network and join the account's (its records win)."""
    from app.network import hub
    try:
        return await hub.adopt_account_network(device_name=body.device_name)
    except hub.HubError as exc:
        raise HTTPException(409, str(exc)) from exc


# ---------------------------------------------------------------------------
# Joining another worker (this worker is the joiner)
# ---------------------------------------------------------------------------

@router.post("/enroll", status_code=status.HTTP_202_ACCEPTED)
async def enroll(body: EnrollRequest, _: str = Depends(require_admin)) -> dict:
    endpoint, code, fingerprint = body.endpoint_url, body.code, body.inviter_fingerprint
    if body.link:
        try:
            parsed = enrollment.parse_join_link(body.link)
        except enrollment.EnrollmentError as exc:
            raise HTTPException(400, str(exc)) from exc
        endpoint = endpoint or parsed["endpoint"]
        code = code or parsed["code"]
        fingerprint = fingerprint or parsed["fingerprint"]
    if not endpoint or not code:
        raise HTTPException(400, "The worker address and the join code are required")
    if engine.context() is not None and not body.replace:
        raise HTTPException(409, "This worker already belongs to a network. Confirm replacing its settings to join another.")
    try:
        return await enrollment.start_enrollment(endpoint_url=endpoint, code=code, inviter_fingerprint=fingerprint or None,
                                                 device_name=body.device_name, leave_current=body.replace)
    except enrollment.EnrollmentError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/enroll")
async def enroll_status(_: str = Depends(require_auth)) -> dict:
    return {"enrollment": await run_sync(enrollment.enrollment_status), "enrolled": engine.context() is not None}


@router.delete("/enroll", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_enroll(_: str = Depends(require_admin)) -> Response:
    await run_sync(enrollment.cancel_enrollment)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Joins arriving at this worker (this worker is the inviter)
# ---------------------------------------------------------------------------

@router.post("/join", status_code=status.HTTP_202_ACCEPTED)
async def receive_join(body: JoinRequest, request: Request) -> dict:
    client_ip = get_client_ip(request)
    _join_limiter.check(client_ip)
    try:
        result = await run_sync(enrollment.receive_join, code=body.code, device=body.device.model_dump(),
                                inviter_fingerprint=body.inviter_fingerprint)
    except enrollment.EnrollmentError as exc:
        raise HTTPException(400, str(exc)) from exc
    _join_limiter.clear(client_ip)
    return result


@router.get("/join/{join_id}")
async def poll_join(join_id: str, secret: str, request: Request) -> dict:
    _join_limiter.check(get_client_ip(request))
    try:
        return await run_sync(enrollment.poll_join, join_id, secret)
    except enrollment.EnrollmentError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/joins")
async def list_joins(_: str = Depends(require_admin)) -> dict:
    return {"joins": await run_sync(enrollment.pending_joins)}


@router.post("/joins/{join_id}/approve")
async def approve_join(join_id: str, body: ApproveJoin, _: str = Depends(require_admin)) -> dict:
    try:
        return await run_sync(enrollment.approve_join, join_id, fingerprint_confirmed=body.fingerprint_confirmed)
    except enrollment.EnrollmentError as exc:
        raise HTTPException(400, str(exc)) from exc
    except engine.NotEnrolled as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/joins/{join_id}/reject")
async def reject_join(join_id: str, _: str = Depends(require_admin)) -> dict:
    try:
        return await run_sync(enrollment.reject_join, join_id)
    except enrollment.EnrollmentError as exc:
        raise HTTPException(404, str(exc)) from exc


# ---------------------------------------------------------------------------
# Peer plane (device tokens)
# ---------------------------------------------------------------------------

@router.post("/peer/auth/challenge")
async def peer_challenge(body: ChallengeRequest, request: Request) -> dict:
    # Unauthenticated by nature; bounded per client address, issued only to
    # a named active member and spendable only by that member's key.
    requester = get_client_ip(request)
    _challenge_limiter.check(requester)
    ctx = engine.context()
    if ctx is not None and ctx.member(body.device_id) is None:
        # A worker that just registered through the account asks before it
        # is admitted: look at the account directory soon (bounded in ``hub``).
        from app.network import hub
        hub.request_directory_refresh()
    member_address = False
    if tokens.at_capacity():
        # Past the global ceiling only member addresses get a challenge: one
        # the member advertises as its own endpoint is recognised here (one
        # that has spent a challenge before, inside ``tokens``).
        row = await run_sync(store.get_member, body.device_id)
        member_address = tokens.is_member_endpoint(requester, (row or {}).get("endpoints") or [])
    return {"challenge": tokens.new_challenge(body.device_id, requester, member_address=member_address),
            "expires_in": tokens.CHALLENGE_TTL_SECONDS,
            # Advertise binding support only while this worker enforces it.
            **({"token_binding": 1} if settings.network_token_binding_enabled else {})}


@router.post("/peer/auth/token")
async def peer_token(body: TokenRequest) -> dict:
    result = await run_sync(tokens.issue_token, device_id=body.device_id, challenge=body.challenge,
                            signature=body.signature, endpoint=body.endpoint, bound_signature=body.bound_signature,
                            token_binding_proof=body.token_binding_proof,
                            binding_present=bool({"endpoint", "bound_signature"} & body.model_fields_set))
    await run_sync(store.touch_member, body.device_id, capabilities=body.capabilities or {},
                   endpoints=body.endpoints or None, version=body.version, incarnation=body.incarnation,
                   platform=body.platform, heartbeat=True)
    transport.note_contact(body.device_id)
    return {**result, "expires_in": tokens.TOKEN_TTL_SECONDS}


@router.get("/peer/ping")
async def peer_ping(device_id: str = Depends(tokens.require_device)) -> dict:
    with request_metrics.metrics.measure("tunnel", "GET /peer/ping"):
        ctx = engine.require_context()
        transport.note_contact(device_id)
        return {"device_id": ctx.device_id, "network_id": ctx.network_id, "generation": ctx.generation,
                "incarnation": ctx.identity.incarnation, "version": settings.version,
                **(await run_sync(transport._description))}


@router.post("/peer/exchange")
async def peer_exchange(body: ExchangeRequest, device_id: str = Depends(tokens.require_device)) -> dict:
    with request_metrics.metrics.measure("tunnel", "POST /peer/exchange"):
        ctx = engine.require_context()
        transport.note_contact(device_id)
        transport.note_watermarks(device_id, body.watermarks, catalog_backlog=body.catalog_backlog,
                                  binding=transport.acknowledgement_binding(ctx, device_id, body.incarnation,
                                                                            body.generation))

        def _work():
            store.touch_member(device_id, capabilities=body.capabilities or {}, endpoints=body.endpoints or None,
                               version=body.version, incarnation=body.incarnation, platform=body.platform,
                               heartbeat=True)
            released = False
            if engine.outbox_held():
                # The journal is the durable offline buffer. Once this comparison
                # opens the hold, publish its delta in this very response (#1978).
                released = transport.release_hold_for_peer_view(device_id, body.watermarks.get(ctx.device_id) or {})
            if body.flush:
                engine.scan_all(strict=True)
            elif released:
                catalog.publish_owned()
            tokens.remember_binding_support(device_id, body.token_binding_proof)
            engine.pass_refused(body.watermarks)  # this worker may never dial that one itself
            ops, heads, snapshot = store.exchange_batch(body.watermarks, limit=body.limit, lane=body.lane,
                                                       exclude_origin=device_id)
            if body.lane is None:
                transport.note_served(device_id, ops, limit=body.limit)
            return {"ops": ops, "watermarks": heads, "generation": ctx.generation,
                    "key_version": ctx.key_version, "incarnation": ctx.identity.incarnation,
                    "endpoints": engine._own_endpoints(), "capabilities": transport._capabilities(),
                    "version": settings.version, "snapshot_required": snapshot,
                    "peer_state": 1, "catch_up": catch_up.VERSION, "retention_ack": transport.RETENTION_ACK, "flushed": body.flush,
                    **({"token_binding_proof": tokens.binding_support_proof(ctx)}
                       if settings.network_token_binding_enabled else {}),
                    "session_watermarks": catalog.transcript_watermarks(body.session_ids, ctx=ctx),
                    "catalog_backlog": catalog.has_events_backlog(ctx=ctx)}

        return await run_sync(_work)


@router.post("/peer/ops")
async def peer_ops(body: OpsRequest, device_id: str = Depends(tokens.require_device)) -> dict:
    with request_metrics.metrics.measure("tunnel", "POST /peer/ops"):
        transport.note_contact(device_id)
        result = await run_sync(engine.apply_batch, body.ops)
        if result.applied:
            transport.forward_pushed(device_id)
        return result.as_dict()


@router.get("/peer/ops/{origin}/{incarnation}/{seq}")
async def peer_op(origin: str, incarnation: int, seq: int, at_or_after: bool = False,
                  device_id: str = Depends(tokens.require_device), highest: bool = False) -> dict:
    """One signed envelope, optionally the first retained op at or after seq.

    Rollback detection needs an op past the caller's watermark, not necessarily
    the advertised head: pruning can remove that head after another origin
    replaces its record. A bare watermark is never rollback proof. With
    ``highest`` the last retained op at or after seq answers instead: within a
    stream the clock grows with seq, so a restored worker learns the newest
    clock it signed before the restore (#1506). Older workers ignore it.
    """
    with request_metrics.metrics.measure("tunnel", "GET /peer/ops/{param}/{param}/{param}"):
        transport.note_contact(device_id)
        if len(origin) > 64 or incarnation < 1 or seq < 1:
            raise HTTPException(400, "Invalid stream identity")

        def _work():
            with store.get_db() as conn:
                from app.network import nested_secret_sync
                cursor = conn.cursor()
                op = store.get_op(cursor, origin, incarnation, seq, at_or_after=at_or_after, highest=highest)
                if (op and op["collection"] == "system_settings"
                        and op["record_id"] in policy.RETIRED_SHARED_SETTING_KEYS and device_id != origin):
                    return None  # only the original signer may use it as rollback proof
                return op if op and nested_secret_sync.ops_compatible([op], device_id, cursor) else None

        op = await run_sync(_work)
        if op is None:
            raise HTTPException(404, "No such operation")
        return {"op": op}


@router.post("/peer/control/{action}")
async def peer_control(action: str, request: Request,
                      device_id: str = Depends(tokens.require_worker_device)) -> dict:
    """The owner side of the runner API: turns, sessions, interrupt, prompt answers, hydrate."""
    from app.network import control
    transport.note_contact(device_id)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(400, "Body must be an object")
    if not control.known_action(action):
        raise HTTPException(404, transport.UNKNOWN_CONTROL_ACTION)
    endpoint = action if re.fullmatch(r"[a-z0-9-]{1,64}", action) else "unknown"
    if action == "handoff" and body.get("phase") == "status":
        # A status read is a long poll: it holds up to the poll wait while the
        # transfer runs and answers as soon as it ends. Time it apart from the
        # hand-off's own phases, and tell the access log that wait is expected.
        from app.network import handoff
        endpoint = "handoff-status"
        request.state.access_log_expected_ms = handoff._POLL_WAIT_S * 1000
    # Only the real scheme or the tunnel listener's attestation counts, as for
    # the Vault UI; a forwarded-proto header on the LAN does not.
    secure = control.inbound_https.set(
        request.url.scheme == "https" or request.scope.get("shuffle.forwarded_https") is True)
    # Controls use device tokens, not the encrypted LAN sync wrapper. Keep
    # them a separate transport so sync apply time cannot be blamed on Git.
    started = time.monotonic()
    metric_status = 500
    try:
        result = await control.handle(action, body, from_device=device_id)
        returned = result.get("status") if isinstance(result, dict) else None
        metric_status = returned if type(returned) is int and 100 <= returned <= 599 else 200
        return result
    except control.UnknownControlAction:
        metric_status = 404
        raise HTTPException(404, transport.UNKNOWN_CONTROL_ACTION) from None
    except KeyError as exc:
        # A missing field inside a handler is a bad request, not an unknown action.
        logger.exception("Control action %s from %s failed on a missing field", action, device_id)
        metric_status = 400
        raise HTTPException(400, f"Missing field: {exc.args[0] if exc.args else exc}") from exc
    except (LookupError, PermissionError, ValueError) as exc:
        detail = str(exc)
        if action in ("handoff", "session-move"):
            from app.network.handoff import log_reason, peer_reason
            logger.warning("Refused %s control for session %s: %s", action, body.get("session_id"),
                           log_reason(exc))
            detail = peer_reason(exc, body)
        code = 404 if isinstance(exc, LookupError) else 409 if isinstance(exc, PermissionError) else 400
        metric_status = code
        raise HTTPException(code, detail) from exc
    except HTTPException as exc:
        metric_status = exc.status_code
        raise
    finally:
        control.inbound_https.reset(secure)
        request_metrics.metrics.record("control", endpoint, metric_status, time.monotonic() - started)


@router.post("/sessions/{session_id}/fork-here", status_code=status.HTTP_201_CREATED)
async def fork_session_here(session_id: str, request: Request, _: str = Depends(require_auth)) -> dict:
    """Continue a session whose owner is offline: a new local session with the mirrored transcript."""
    from app.api.sessions_helpers import require_transcript_session
    from app.network import control
    # 404 unknown, 403 outside the API user's scope or the transcript rule
    # (#1877): the copy carries the whole transcript.
    await require_transcript_session(request, session_id)
    api_user = getattr(request.state, "api_user", None)

    def _fork() -> dict:
        from app.core.mobile_tool_identity import request_principal
        # The copy is the caller's chat: a paired device keeps it (#1877).
        return control.fork_here(session_id, api_user_id=(api_user or {}).get("id") if api_user else None,
                                 creator=request_principal(request))

    try:
        result = await run_sync(_fork)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    engine.kick()
    return result


@router.post("/runners/{device_id}/sessions/{session_id}/hydrate")
async def hydrate_session(device_id: str, session_id: str, request: Request, _: str = Depends(require_auth)) -> dict:
    """Ask the owner to publish an old transcript so this mirror can show it."""
    from app.api.sessions_helpers import require_session
    from app.network import control
    await require_session(request, session_id)
    try:
        return await control.hydrate(device_id, session_id)
    except control.RunnerUnreachable as exc:  # maybe-applied: hydrating again is harmless
        raise HTTPException(503, f"The owning worker is offline: {exc}") from exc
    except (control.ControlRefused, engine.NotEnrolled) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/peer/snapshot")
async def peer_snapshot(collection: Optional[str] = None, offset: int = 0,
                        device_id: str = Depends(tokens.require_device)) -> dict:
    with request_metrics.metrics.measure("tunnel", "GET /peer/snapshot"):
        transport.note_contact(device_id)
        if collection is None:
            return await run_sync(engine.snapshot_manifest)
        # Retired collections answer with an empty page for joiners on older builds.
        if collection not in policy.COLLECTIONS and collection not in policy.RETIRED_COLLECTIONS:
            raise HTTPException(404, "Unknown collection")
        return await run_sync(engine.snapshot_chunk, collection, max(0, offset), recipient=device_id)


@router.post("/startup-sync")
async def desktop_startup_sync(_: str = Depends(require_admin)) -> dict:
    from app.network import startup_sync
    return await startup_sync.synchronize(launch=True)


@router.post("/peer/state")
async def peer_state(prepare: bool = False, format: int = 1, device_id: str = Depends(tokens.require_device)) -> dict:
    """A state copy for ``device_id``. ``format`` 2 leaves transcripts out (see ``peer_snapshot``)."""
    with request_metrics.metrics.measure("tunnel", _state_metric_endpoint(prepare)):
        from app.network import peer_snapshot
        try:
            return await run_sync(peer_snapshot.state, device_id, prepare=prepare,
                                  fmt=peer_snapshot.requested_format(format))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc


@router.post("/peer/catch-up")
async def peer_catch_up(request: Request, device_id: str = Depends(tokens.require_device)) -> dict:
    """The current version of every record that changed while the caller was away."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    with request_metrics.metrics.measure("tunnel", "POST /peer/catch-up"):
        return await _peer_catch_up(body, device_id)


async def _peer_catch_up(body: Any, device_id: str) -> dict:
    transport.note_contact(device_id)
    try:
        reply = await run_sync(catch_up.serve, device_id, body)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    # It holds all this once the reply applied: do not push the same backlog.
    transport.note_catch_up(device_id, reply["watermarks"])
    return reply


@router.post("/peer/catch-up/deliver")
async def peer_catch_up_deliver(request: Request, device_id: str = Depends(tokens.require_device)) -> dict:
    """The caller brings this worker, which cannot reach it, what changed."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    with request_metrics.metrics.measure("tunnel", "POST /peer/catch-up/deliver"):
        return await _peer_catch_up_deliver(body, device_id)


async def _peer_catch_up_deliver(body: Any, device_id: str) -> dict:
    transport.note_contact(device_id)
    if not isinstance(body, dict):
        raise HTTPException(400, "Body must be an object")
    try:
        result = await transport.receive_catch_up(device_id, body.get("reply"))
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(409, str(exc)) from exc
    if result.get("request") is None:
        transport.forward_pushed(device_id)
    return result


@router.post("/peer/transcripts")
async def peer_transcripts(request: Request, device_id: str = Depends(tokens.require_device)) -> dict:
    """Transcript events a worker still needs after a first copy that left them out."""
    with request_metrics.metrics.measure("tunnel-setup", "POST /peer/transcripts"):
        try:
            body = await request.json()
        except ValueError:
            body = None
    with request_metrics.metrics.measure("tunnel", "POST /peer/transcripts"):
        return await _peer_transcripts(body, device_id)


async def _peer_transcripts(body: Any, device_id: str) -> dict:
    from app.network import transcripts
    transport.note_contact(device_id)
    if not isinstance(body, dict):
        raise HTTPException(400, "Body must be an object")
    max_bytes = body.get("max_bytes", transcripts.REPLY_BYTES)
    if type(max_bytes) is not int:
        raise HTTPException(400, "Invalid max_bytes")
    try:
        return await run_sync(transcripts.serve, device_id, body.get("sessions"), max_bytes)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/peer/state/{transfer}/{index}")
async def peer_state_page(transfer: str, index: int, device_id: str = Depends(tokens.require_device)):
    with request_metrics.metrics.measure("tunnel", "GET /peer/state/{param}/{param}"):
        from app.network import peer_snapshot
        try:
            raw = await run_sync(peer_snapshot.page, device_id, transfer, index)
        except (ValueError, FileNotFoundError) as exc:
            raise HTTPException(409, "Peer transfer expired; start a new transfer") from exc
        return Response(raw, media_type="application/json")


@router.get("/peer/blob/{hash_value}/parts/{index}")
async def peer_file_part(hash_value: str, index: int, device_id: str = Depends(tokens.require_device)) -> dict:
    with request_metrics.metrics.measure("tunnel", "GET /peer/blob/{param}/parts/{param}"):
        from app.network import peer_files
        if len(hash_value) != 64 or any(c not in "0123456789abcdef" for c in hash_value):
            raise HTTPException(400, "Invalid hash")
        try:
            return await run_sync(peer_files.part, hash_value, index, device_id)
        except FileNotFoundError as exc:
            raise HTTPException(404, "File not held here") from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc


# ---------------------------------------------------------------------------
# Peer plane on the LAN (sealed sessions, see ``app.network.lan``)
# ---------------------------------------------------------------------------

async def _require_lan() -> engine.NetworkContext:
    """The network context, or 404 (an older worker answers the same) when LAN-direct is off here."""
    ctx = engine.context()
    if ctx is None or not await run_sync(lan.lan_direct_enabled):
        raise HTTPException(404, "Not Found")
    return ctx


@router.post(lan.HELLO_PATH.removeprefix("/api/v1/network"))
async def peer_lan_hello(body: LanHelloRequest, request: Request) -> dict:
    # Bounded like ``/peer/auth/challenge``: the challenge comes from the same
    # pool, and once a hello answers it, it buys only this LAN session (never a device token).
    requester = get_client_ip(request)
    _challenge_limiter.check(requester)
    ctx = await _require_lan()
    member_address = False
    if tokens.at_capacity() or lan.at_capacity():
        row = await run_sync(store.get_member, body.device_id)
        member_address = tokens.is_member_endpoint(requester, (row or {}).get("endpoints") or [])
    challenge = tokens.new_challenge(body.device_id, requester, member_address=member_address)
    try:
        return lan.server_hello(ctx, device_id=body.device_id, client_ephemeral=body.ephemeral, challenge=challenge,
                                requester=requester, member_address=member_address)
    except lan.LanBusy as exc:
        raise HTTPException(429, str(exc), headers={"Retry-After": str(tokens.CHALLENGE_RETRY_AFTER_SECONDS)}) from exc
    except lan.LanRejected as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post(lan.SESSION_PATH.removeprefix("/api/v1/network"))
async def peer_lan_session(body: LanSessionRequest) -> dict:
    ctx = await _require_lan()
    try:
        result = lan.server_session(ctx, device_id=body.device_id, challenge=body.challenge, signature=body.signature)
    except lan.LanRejected as exc:
        raise HTTPException(403, str(exc)) from exc
    # Only liveness here: the member's description arrives sealed, with the exchange.
    await run_sync(store.touch_member, body.device_id, heartbeat=True)
    transport.note_contact(body.device_id)
    return result


def _flag(value: Any) -> bool:
    return str(value).lower() in ("1", "true", "yes")


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 1


def _state_metric_endpoint(prepare: bool) -> str:
    return f"POST /peer/state?prepare={int(bool(prepare))}"


_LAN_PREFIX = "/api/v1/network/peer"
# The sync subset of the peer plane: every one is safe to repeat over the
# tunnel when a LAN answer is lost. Control, workspace, browser and usage
# routes stay on device tokens.
_LAN_ROUTES = (
    ("GET", re.compile(r"/ping"), lambda m, q, b, d: peer_ping(device_id=d)),
    ("POST", re.compile(r"/exchange"), lambda m, q, b, d: peer_exchange(ExchangeRequest.model_validate(b or {}), d)),
    ("POST", re.compile(r"/ops"), lambda m, q, b, d: peer_ops(OpsRequest.model_validate(b or {}), d)),
    ("GET", re.compile(r"/ops/([^/]{1,64})/(\d{1,18})/(\d{1,18})"),
     lambda m, q, b, d: peer_op(m[1], int(m[2]), int(m[3]), at_or_after=_flag(q.get("at_or_after", False)),
                                highest=_flag(q.get("highest", False)), device_id=d)),
    ("POST", re.compile(r"/state"), lambda m, q, b, d: peer_state(_flag(q.get("prepare", False)),
                                                                  _int(q.get("format", 1)), d)),
    ("POST", re.compile(r"/catch-up"), lambda m, q, b, d: _peer_catch_up(b, d)),
    ("POST", re.compile(r"/catch-up/deliver"), lambda m, q, b, d: _peer_catch_up_deliver(b, d)),
    ("POST", re.compile(r"/transcripts"), lambda m, q, b, d: _peer_transcripts(b, d)),
    ("GET", re.compile(r"/state/([A-Za-z0-9_-]{1,128})/(\d{1,9})"),
     lambda m, q, b, d: peer_state_page(m[1], int(m[2]), d)),
    ("GET", re.compile(r"/blob/([0-9a-f]{64})/parts/(\d{1,9})"),
     lambda m, q, b, d: peer_file_part(m[1], int(m[2]), d)),
)


_LAN_METRIC_ROUTES = tuple(
    (verb, pattern, verb + " /peer" + re.sub(r"\([^)]*\)", "{param}", pattern.pattern))
    for verb, pattern, _ in _LAN_ROUTES
)


def _lan_metric_endpoint(call: dict) -> str:
    """Only registered route shapes, never raw peer-selected paths/IDs."""
    method, path = call["m"], call["p"]
    if path.startswith(_LAN_PREFIX):
        for verb, pattern, endpoint in _LAN_METRIC_ROUTES:
            if verb == method and pattern.fullmatch(path[len(_LAN_PREFIX):]):
                if endpoint == "POST /peer/state":
                    query = call.get("q") if isinstance(call.get("q"), dict) else {}
                    return _state_metric_endpoint(_flag(query.get("prepare", False)))
                return endpoint
    return "unmatched"


async def _dispatch_lan(call: dict, device_id: str) -> tuple[int, str, bytes]:
    method, path = call["m"], call["p"]
    query = call.get("q") if isinstance(call.get("q"), dict) else {}
    handler = match = None
    if path.startswith(_LAN_PREFIX):
        for verb, pattern, fn in _LAN_ROUTES:
            found = pattern.fullmatch(path[len(_LAN_PREFIX):])
            if verb == method and found:
                handler, match = fn, found
                break
    if handler is None:
        return 404, "application/json", b'{"detail":"Not available on the LAN session"}'
    metric_context = request_metrics.in_lan_dispatch.set(True)
    try:
        result = await handler(match, query, call.get("b"), device_id)
    except HTTPException as exc:
        return exc.status_code, "application/json", json.dumps({"detail": exc.detail}).encode("utf-8")
    except ValidationError as exc:
        detail = jsonable_encoder(exc.errors(include_url=False, include_context=False))
        return 422, "application/json", json.dumps({"detail": detail}).encode("utf-8")
    except Exception:  # noqa: BLE001
        logger.exception("LAN call %s %s from %s failed", method, path, device_id)
        return 500, "application/json", b'{"detail":"Internal error"}'
    finally:
        request_metrics.in_lan_dispatch.reset(metric_context)
    if isinstance(result, Response):
        return result.status_code, result.media_type or "application/octet-stream", bytes(result.body)
    return 200, "application/json", json.dumps(jsonable_encoder(result), separators=(",", ":")).encode("utf-8")


@router.post(lan.CALL_PATH.removeprefix("/api/v1/network"))
async def peer_lan_call(request: Request) -> Response:
    """One sealed request; the answer is sealed to the same session and sequence number."""
    with request_metrics.metrics.measure("lan-setup", "POST /peer/lan/call"):
        ctx = await _require_lan()
        session_id = request.headers.get(lan.SESSION_HEADER, "")
        try:
            seq = int(request.headers.get(lan.SEQ_HEADER, ""))
        except ValueError:
            raise HTTPException(401, "LAN session refused") from None
        # Refuse a session this worker does not hold before reading a body of up
        # to CALL_MAX_BYTES (the caller opens a new session or uses the tunnel).
        if not lan.session_known(session_id):
            raise HTTPException(401, "LAN session refused")
        body = bytearray()
        async for piece in request.stream():
            body.extend(piece)
            if len(body) > lan.CALL_MAX_BYTES:
                raise HTTPException(413, "Call too large")
        try:
            session, call = await run_sync(lan.server_open_call, ctx, session_id, seq, bytes(body))
        except lan.LanRejected as exc:
            # Unsealed and generic: the caller opens a new session or uses the tunnel.
            logger.debug("LAN call refused: %s", exc)
            raise HTTPException(401, "LAN session refused") from exc
    endpoint = _lan_metric_endpoint(call)
    # The access log names the call this envelope carried (a route shape, never a raw path).
    request.state.access_log_inner = endpoint
    started, status_code = time.monotonic(), 500
    try:
        status_code, media_type, raw = await _dispatch_lan(call, session.device_id)
    finally:
        request_metrics.metrics.record("lan", endpoint, status_code, time.monotonic() - started)
    return Response(lan.seal_reply(session, seq, status_code, media_type, raw), media_type="application/octet-stream")


def _advertised_addresses() -> dict:
    from app.network import advertisements
    return {"addresses": advertisements.owner_urls(), "advertised": engine._own_endpoints()}


@router.get("/advertised-addresses")
async def get_advertised_addresses(_: str = Depends(require_admin)) -> dict:
    return await run_sync(_advertised_addresses)


@router.put("/advertised-addresses")
async def put_advertised_addresses(body: AdvertisedAddresses, _: str = Depends(require_admin)) -> dict:
    from app.network import advertisements

    def _save():
        advertisements.set_owner_urls(body.addresses)
        # The local setting is not replicated. Only this worker's ordinary
        # signed presence publishes its resolved URLs to the other members.
        engine.publish_presence(capabilities=transport._capabilities(), version=settings.version)
        return _advertised_addresses()

    try:
        result = await run_sync(_save)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    engine.kick()
    return result


def _lan_settings() -> dict:
    return {"enabled": lan.lan_direct_enabled(), "addresses": lan.owner_addresses(),
            "advertised": engine._own_endpoints()}


@router.get("/lan")
async def get_lan_settings(_: str = Depends(require_admin)) -> dict:
    """Direct LAN sync between this account's workers: on or off, and extra addresses to advertise."""
    return await run_sync(_lan_settings)


@router.put("/lan")
async def put_lan_settings(body: LanSettings, _: str = Depends(require_admin)) -> dict:
    def _save() -> dict:
        if body.addresses is not None:
            lan.set_owner_addresses(body.addresses)
        if body.enabled is not None:
            lan.set_lan_direct_enabled(body.enabled)
        return _lan_settings()

    try:
        result = await run_sync(_save)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if body.enabled is False:
        # Off at once, both ways: sessions peers opened here and ours to them.
        lan.drop_sessions()
        transport.drop_lan_sessions()
    engine.kick()
    return result

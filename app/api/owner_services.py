"""Owner spending limits and agent identities, with installed-client HTTP aliases.

Normal owner authentication and same-origin CSRF apply to both prefixes. Only
these shared endpoints have aliases; the hidden home and research API stay gone.
The legacy aliases may be removed in a later release after clients have upgraded.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.api import agent_notification
from app.api.auth import require_admin
from app.core import owner_services as service
from app.core import spending_limits as limits
from app.core.owner_compat import LEGACY_HTTP_PREFIX
from app.core.watch_manager import watch_manager
from app.db import spending_limits as limits_db
from app.db.async_database import run_sync

_routes = APIRouter(dependencies=[Depends(require_admin)])
router = APIRouter(tags=["Owner coordination"])


class LimitsUpdate(BaseModel):
    """The owner's spending and job time limits; omitted fields keep their value.

    Switching the spending limit off needs ``confirm_spend_limit_off: true``.
    """
    model_config = ConfigDict(extra="forbid")
    spend_limit_enabled: bool | None = None
    daily_spend_limit_usd: float | None = Field(
        None, ge=limits_db.SPEND_BOUNDS[0], le=limits_db.SPEND_BOUNDS[1], allow_inf_nan=False,
    )
    job_limit_enabled: bool | None = None
    max_job_minutes: int | None = Field(
        None, ge=limits_db.MINUTE_BOUNDS[0], le=limits_db.MINUTE_BOUNDS[1],
    )
    confirm_spend_limit_off: bool | None = None


class AgentIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(None, min_length=1, max_length=80)
    # Retired: older clients still send an avatar preset. Accepted and ignored.
    avatar_id: Any = Field(None, exclude=True)

    @field_validator("name", mode="before")
    @classmethod
    def stripped_name(cls: type[AgentIdentity], value: Any) -> Any:
        # Strip before min_length runs, so a whitespace-only name is a 422.
        return value.strip() if isinstance(value, str) else value


async def _value_error_call(fn: Callable[..., Any], *args: Any) -> Any:
    try:
        return await run_sync(fn, *args)
    except ValueError as exc:
        status = 404 if "does not exist" in str(exc) else 409
        raise HTTPException(status, str(exc)) from exc


@_routes.get("/limits")
async def read_limits() -> Any:
    """The owner's limits and today's spend for coordination work."""
    return await run_sync(limits.status)


@_routes.put("/limits")
@_routes.patch("/limits")
async def update_limits(body: LimitsUpdate) -> Any:
    changes = body.model_dump(exclude_unset=True)
    confirmed = changes.pop("confirm_spend_limit_off", None) is True
    for key, value in changes.items():
        if value is None:
            raise HTTPException(422, f"{key} cannot be null")
    if changes.get("spend_limit_enabled") is False and not confirmed:
        raise HTTPException(
            409, "Confirm switching the spending limit off (confirm_spend_limit_off: true)",
        )
    await _value_error_call(limits_db.update, service.assistant_id(), changes)
    # Enforce a lowered limit now rather than on the next loop pass.
    watch_manager.notify()
    return await run_sync(limits.status)


@_routes.get("/agents")
async def read_agent_identities() -> Any:
    return await run_sync(service.agent_identities)


@_routes.patch("/agents/{agent_id}/identity")
async def update_agent_identity(agent_id: str, body: AgentIdentity) -> Any:
    return await _value_error_call(service.update_agent_identity, agent_id, body.name)


class OwnerAgentCreate(BaseModel):
    """Create the owner's always-on agent; every field is optional."""
    model_config = ConfigDict(extra="forbid")
    # The worker it lives on; omitted, an always-on worker is chosen.
    worker_id: str | None = Field(None, min_length=1, max_length=200)


# The always-on agent (#2261) has no legacy alias: only /api/v1/owner/agent.
_agent_routes = APIRouter(dependencies=[Depends(require_admin)])


@_agent_routes.get("/agent")
async def read_owner_agent() -> Any:
    """The owner's agent, or null when none has been created."""
    from app.core import owner_agent

    return await owner_agent.read()


@_agent_routes.post("/agent")
async def create_owner_agent(body: OwnerAgentCreate | None = None) -> Any:
    """Create the owner's agent and its conversation, or return the existing one."""
    from app.core import owner_agent

    try:
        return await owner_agent.ensure(body.worker_id if body else None)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


class OwnerAgentRename(BaseModel):
    """The always-on agent's new name: one line, trimmed, 1 to 80 characters."""
    model_config = ConfigDict(extra="forbid")
    name: str

    @field_validator("name")
    @classmethod
    def _clean(cls: type[OwnerAgentRename], value: str) -> str:
        from app.core.owner_agent import clean_name

        return clean_name(value)


@_agent_routes.patch("/agent")
async def rename_owner_agent(body: OwnerAgentRename) -> Any:
    """Rename the owner's agent and its conversation; the agent as ``GET`` shows it.

    409 with a sentence, and nothing renamed, when there is no agent or its
    worker is offline or needs an update.
    """
    from app.core import owner_agent

    try:
        return await owner_agent.rename(body.name)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@_agent_routes.delete("/agent")
async def retire_owner_agent() -> Any:
    """Retire the owner's agent: it stops, its duties stop, its chat becomes ordinary.

    ``{"retired": false}`` when no agent is active (a repeat is harmless); 409
    with a sentence when the agent's worker is offline or needs an update.
    """
    from app.core import owner_agent

    try:
        return await owner_agent.retire()
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


class ActionDecision(BaseModel):
    """The owner's decision on one pending action, from a card.

    ``expected_hash`` is the ``payload_hash`` of the card that was shown;
    ``edited_payload`` (approve only) is the card's edited payload;
    ``request_id`` makes a retry of this request safe; ``expected_attempts``
    (``send_again`` only, required there) is the attempt count the card
    showed. The first value, ``resend``, is refused like any unknown one.
    """
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "skip", "done", "dismiss", "send_again"]
    expected_hash: str = Field(..., min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")
    edited_payload: dict[str, Any] | None = None
    request_id: str | None = Field(None, min_length=1, max_length=200)
    expected_attempts: int | None = Field(None, ge=0, strict=True)

    @model_validator(mode="after")
    def _resend_has_request_id(self) -> "ActionDecision":
        if self.decision == "send_again" and not (self.request_id or "").strip():
            raise ValueError("send_again needs a request_id, one per tap, so a retried tap never sends twice")
        if self.decision == "send_again" and self.expected_attempts is None:
            raise ValueError("send_again needs expected_attempts, the attempt count the card showed")
        return self


def _refused(exc: Exception) -> HTTPException:
    from app.core import agent_actions

    if isinstance(exc, agent_actions.DecideRefused):
        status = 404 if isinstance(exc, agent_actions.NotFound) else 409
        return HTTPException(status, agent_actions.refusal_body(exc))
    return HTTPException(409, {"code": "unavailable", "message": str(exc), "action": None})


@_agent_routes.get("/agent/actions")
async def list_agent_actions(
    state: Literal["open", "needs_owner", "all"] = "open",
    ids: str | None = Query(None, max_length=4000),
    limit: int = Query(50, ge=1, le=200),
) -> Any:
    """The agent's pending actions, newest first, from whichever worker holds it.

    ``state``: ``open`` (waiting, approved, executing, handed, unsure),
    ``needs_owner`` (waiting, handed, unsure) or ``all``. ``ids``: a
    comma-separated list of action ids (at most 100) to read only those.
    """
    from app.core import agent_actions

    wanted = [part.strip() for part in ids.split(",") if part.strip()] if ids else None
    if wanted and len(wanted) > 100:
        raise HTTPException(422, "At most 100 ids")
    try:
        return await agent_actions.list_actions(state, wanted, limit)
    except agent_actions.Unavailable as exc:
        raise _refused(exc) from exc


@_agent_routes.post("/agent/actions/{action_id}/decide")
async def decide_agent_action(action_id: str, body: ActionDecision) -> Any:
    """Approve, skip, mark done or dismiss one action, exactly as its card showed it.

    An ``unsure`` action (nobody could tell whether it went) takes ``done``
    (it went), ``dismiss`` (it didn't; the owner handles it) or ``send_again``
    (send it once more; this card button is the only way to cause that).

    ``{"action": {...}, "already": bool}``; 409 ``{"detail": {"code",
    "message", "action"}}`` when refused (``needs_card``: the card is out of
    date; ``already_decided``: decided differently before; ``refused``;
    ``unavailable``: the agent's worker could not be asked), 404 for an
    unknown action.
    """
    from app.core import agent_actions

    try:
        decided = await agent_actions.decide_anywhere(
            action_id, body.decision, expected_hash=body.expected_hash,
            edited_payload=body.edited_payload, request_id=body.request_id, via="app",
            expected_attempts=body.expected_attempts,
        )
    except (agent_actions.DecideRefused, agent_actions.Unavailable) as exc:
        raise _refused(exc) from exc
    already = decided.pop("already")
    return {"action": decided, "already": already}


router.include_router(_routes, prefix="/api/v1/owner")
router.include_router(_agent_routes, prefix="/api/v1/owner")
# The phone's agent notification text: a mobile key, not require_admin (#2261).
router.include_router(agent_notification.router)
# Thin aliases for installed desktop/mobile clients and older workers.
router.include_router(_routes, prefix=LEGACY_HTTP_PREFIX, include_in_schema=False)

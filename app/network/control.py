"""Driving a session that executes on another device.

The UI on worker A works against A's own database, where a session owned by
B is a read-only mirror. Anything that must run on B is a control request:

    submit a turn            -> B enqueues it exactly as a local send
    create a session on B    -> B creates the row (it is the owner) and
                                enqueues the first turn
    interrupt                -> B flips the live turn like its own stop button
    answer a prompt          -> B resolves the pending interaction
    hydrate a transcript     -> B publishes an old session's events

A calls B's ``/api/v1/network/peer/control/...`` with a device token; the
outcome shows up in A's mirror through the event feed. When B is
unreachable the caller gets ``RunnerUnreachable`` and the UI offers to fork
the mirrored transcript into a new session on an online runner.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
import time
from contextlib import nullcontext
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlsplit

import httpx
from fastapi.encoders import jsonable_encoder

from app.core.owner_compat import REMOTE_USAGE_ACTION
from app.db import network as store
from app.db.async_database import run_sync
from app.network import engine, membership, runners, transport

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT = 20.0
# Opening a connection (DNS, TCP, TLS) gets this long per address, whatever
# the action's own timeout.
CONNECT_TIMEOUT = 10.0
# When every address failed to connect, try them all once more after a pause:
# nothing reached the peer, so even a mutation is safe to send again.
CONNECT_ROUNDS = 2
CONNECT_RETRY_DELAY = 1.0

# A strict ref name: no leading dash or dot, no "..", "@{", control
# characters, spaces, path tricks or the characters refs may not contain.
_BRANCH_RE = re.compile(
    r"^(?![-.])(?!.*\.\.)(?!.*@\{)(?!.*//)(?!.*/\.)(?!.*\.lock(?:/|$))"
    r"[^\x00-\x20\x7f~^:?*\[\\]+(?<![/.])$")


class RunnerUnreachable(RuntimeError):
    pass


class MaybeApplied(RunnerUnreachable):
    """The request reached the peer but no answer came back (a timeout, a
    dropped connection, or a server error): it may have been applied. Resend
    it only to a peer that drops a repeated ``command_id``."""


def may_have_applied(exc: BaseException) -> bool:
    """Whether a failed :func:`call` may still have been applied by the peer.

    True for :class:`MaybeApplied` (a timeout, a dropped connection, an
    unreadable answer or any 5xx); False for a refusal (4xx) and for a call
    that never reached the peer. Read the type, never the error text: a 5xx
    message does not carry the timeout wording.
    """
    return isinstance(exc, MaybeApplied)


class UnknownControlAction(LookupError):
    """No handler is registered for the requested control action."""


class ControlRefused(RuntimeError):
    """The owner answered with an error (4xx)."""

    # That answer's HTTP status; None for a refusal raised here (no route
    # qualifies, an incapable owner) rather than answered by the owner.
    status: Optional[int] = None
    # The owner said it has no such action (see ``transport.PeerError.unknown_action``).
    unknown_action = False


class InsecureRoute(ControlRefused):
    """A request that must not travel in the clear has no HTTPS route to the peer."""


# Set by the /peer/control endpoint for the request being handled: whether it
# reached this worker over HTTPS (directly, or through the tunnel's attested
# loopback listener). Handlers that accept private inputs refuse them otherwise.
inbound_https: contextvars.ContextVar[bool] = contextvars.ContextVar("control_inbound_https", default=False)


# ---------------------------------------------------------------------------
# Client side (the device whose UI is driving)
# ---------------------------------------------------------------------------

# Only panel reads use saved answers. Control operations always ask the owner.
_panel_reads: dict[tuple[str, str], dict] = {}


def forget_panel_read(kind: str, peer_id: str) -> None:
    _panel_reads.pop((kind, peer_id), None)


def retain_panel_peers(kind: str, peers: set[str]) -> None:
    for key in list(_panel_reads):
        if key[0] == kind and key[1] not in peers:
            forget_panel_read(*key)


async def panel_read(kind: str, peer_id: str, read, on_changed=None, *, max_age=None, revision=None):
    """Reuse a current live answer only while another read is in progress."""
    from app.core.project_setup import peer_status_generation

    def generation():
        # Routine context reloads preserve the same network and device.
        ctx = engine.cached_context()
        network = ctx and (ctx.network_id, ctx.device_id, ctx.identity.incarnation, ctx.generation)
        return network, peer_status_generation(peer_id)

    key = kind, peer_id
    entry = _panel_reads.get(key)
    current = generation()
    if not entry or entry["generation"] != current:
        entry = _panel_reads[key] = {"generation": current, "task": None, "answer": None}

    def check_current():
        if entry is not _panel_reads.get(key) or generation() != current:
            raise RunnerUnreachable("Peer changed during panel read")

    clock = asyncio.get_running_loop().time

    async def refresh():
        try:
            answer = await read()
            check_current()
            old, entry["answer"] = entry["answer"], answer
            entry["answered_at"], entry["revision"] = clock(), revision
            if on_changed and old is not None and old != answer:
                on_changed()
            return answer
        except BaseException:
            entry["answer"] = None
            raise
        finally:
            entry["task"] = None

    if entry["task"] is None:
        entry["task"] = asyncio.create_task(refresh())
        # Retrieve a failed refresh even after the panel has returned.
        entry["task"].add_done_callback(lambda t: None if t.cancelled() else t.exception())
    task = entry["task"]
    if (entry["answer"] is not None and entry["revision"] == revision
            and (max_age is None or clock() - entry["answered_at"] < max_age)):
        done, _ = await asyncio.wait({task}, timeout=0.1)
        if not done:
            check_current()
            return entry["answer"]
    return await asyncio.shield(task)


# Every session column owner_of reads. A row without them counts as ours.
OWNER_COLUMNS = ("owner_device_id", "instance_id")


def owner_of(session_row: Dict[str, Any]) -> Optional[str]:
    """The device id that executes this session, or None when it is ours."""
    ctx = engine.context()
    if ctx is None:
        return None
    owner = session_row.get("owner_device_id")
    if not owner:
        instance = (session_row.get("instance_id") or "").strip()
        owner = runners.device_for_instance(instance) if instance else None
    if owner in (None, ctx.device_id):
        return None
    return owner


# Actions whose refusal can name background tasks (see handoff.peer_reason).
NAMED_REFUSAL_ACTIONS = frozenset({"handoff", "session-move"})


async def call(device_id: str, action: str, body: Optional[Dict[str, Any]] = None, *, timeout: float | None = None,
               secure: bool = False, on_dispatch: Optional[Callable[[bool], None]] = None,
               client: Optional[httpx.AsyncClient] = None) -> Dict[str, Any]:
    """POST a control action to the owner with a device token.

    ``secure`` sends only to the peer's HTTPS addresses, and raises
    ``InsecureRoute`` when it has none, for a payload carrying private inputs.
    ``on_dispatch(True)`` is called just before each request for the action
    itself starts, and ``on_dispatch(False)`` when that request failed in a way
    that proves the peer did not apply it (no connection, or a rejected token).
    A caller cancelled while the last value is False (or before any call)
    knows the action was not applied; True means it may have been.
    ``client`` is the caller's own, kept open between calls: a connection made
    per call costs more round trips than the request. The caller closes it.
    """
    ctx = engine.require_context()
    known = ctx.member(device_id)
    if known is not None and known.status != membership.STATUS_ACTIVE:
        # A removed device is untrusted: never hand it a prompt, an answer or
        # a stop. Its sessions stay read-only mirrors here (fork to continue).
        raise RunnerUnreachable("The owning worker was removed from this network")
    link = transport._links.get(device_id)
    if link is None:
        member = await run_sync(store.get_member, device_id)
        if member is None:
            raise RunnerUnreachable("Unknown device")
        from app.network.endpoints import peer_endpoints
        link = transport.PeerLink(device_id, peer_endpoints(member, engine.presence_of(device_id)))
        transport._links[device_id] = link
    if not link.endpoints:
        raise RunnerUnreachable("The owning worker has no reachable address")
    if secure and not any(_https(route) for route in link.endpoints):
        raise InsecureRoute("The owning worker has no HTTPS address")
    # DB-backed control payloads contain datetimes (notably session rows).
    # httpx does not apply FastAPI's response encoding to outgoing JSON.
    payload = jsonable_encoder(body or {})
    if action in NAMED_REFUSAL_ACTIONS:
        # This build logs a hand-off refusal through handoff.log_reason, so the
        # owner may send it background task names. Sent on every request, as
        # the reply to this request is what carries them (handoff.peer_reason).
        payload = {**payload, "named_refusal": 1}
    # A long action timeout (a handoff waits up to 600s) must not also be the
    # time spent waiting on an address that never accepts the connection.
    capped = transport.connect_timeout.set(CONNECT_TIMEOUT) if transport.connect_timeout.get() is None else None
    failures: List[BaseException] = []
    tried: List[str] = []
    try:
        async with httpx.AsyncClient(follow_redirects=False) if client is None else nullcontext(client) as client:
            for round_ in range(CONNECT_ROUNDS):
                if round_:
                    await asyncio.sleep(CONNECT_RETRY_DELAY)
                failures.clear()
                tried = [route for route in link.routes() if not secure or _https(route)]
                for route in tried:
                    try:
                        result = await _post(link, client, ctx, route, action, payload, timeout, on_dispatch)
                    except _RouteFailed as exc:
                        failures.append(exc.cause)
                        continue
                    except transport.PeerError as exc:
                        raise _refusal(exc) from exc
                    except (httpx.HTTPError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                        # The request may have reached the owner: never resend it.
                        # An unreadable 2xx body (a proxy page, a truncated
                        # answer) came after the action was dispatched.
                        peer, me = await run_sync(_names, ctx, device_id)
                        what = ("did not answer in time" if isinstance(exc, httpx.TimeoutException)
                                else "dropped the connection" if isinstance(exc, httpx.HTTPError)
                                else "sent an answer that could not be read")
                        raise MaybeApplied(
                            f"{peer} {what} while handling a request from {me}. "
                            "It may still have been applied; check before retrying.") from exc
                    transport.note_contact(device_id)
                    return result
                # Another round only helps a transient failure to connect (a
                # DNS or network blip). A route that answered with an error,
                # such as a tunnel whose worker is down, will answer the same.
                if not all(_connect_level(f) for f in failures):
                    break
    finally:
        if capped is not None:
            transport.connect_timeout.reset(capped)
    peer, me = await run_sync(_names, ctx, device_id)
    unreachable = RunnerUnreachable(_unreachable_message(peer, me, failures, len(tried)))
    # Every route's failure, not just the chained last one, for callers that
    # judge the whole attempt (one TLS refusal among refused routes is a fault).
    unreachable.route_failures = tuple(failures)
    raise unreachable from (failures[-1] if failures else None)


def _https(route: str) -> bool:
    try:
        return urlsplit(route).scheme == "https"
    except ValueError:
        return False


def _refusal(exc: "transport.PeerError") -> Exception:
    """The owner answered the action itself with an error."""
    message = str(exc)
    if message.startswith("HTTP 4"):
        refused = ControlRefused(message.split(" ", 2)[-1] if " " in message else message)
        refused.status = exc.status
        refused.unknown_action = exc.unknown_action
        return refused
    # A server error can come after the handler did its work.
    return MaybeApplied(message)


class _RouteFailed(Exception):
    """The request did not reach the peer at this address (safe to try another)."""

    def __init__(self, cause: BaseException):
        super().__init__(str(cause))
        self.cause = cause


async def _post(link: "transport.PeerLink", client: httpx.AsyncClient, ctx, route: str, action: str,
                payload: Any, timeout: float | None,
                on_dispatch: Optional[Callable[[bool], None]] = None) -> Dict[str, Any]:
    """POST the action at one address.

    Raises ``_RouteFailed`` only when nothing was dispatched: authentication
    failed (it precedes the action), or the connection for the action itself
    could not be opened. Once the request may have been sent, a timeout or a
    dropped connection propagates and is final, so a mutation is never
    applied twice.
    """
    try:
        await link.authenticate(client, ctx, at=route)
    except transport.PeerError as exc:
        raise _RouteFailed(exc) from exc
    def dispatching(sent: bool) -> None:
        if on_dispatch is not None:
            on_dispatch(sent)

    for attempt in range(2):
        dispatching(True)
        try:
            return await link._request(
                client, "POST", f"/api/v1/network/peer/control/{action}", json_body=payload, base=route,
                **({"timeout": timeout} if timeout is not None else {}),
            )
        except transport.PeerTokenRejected:
            # A worker restart invalidates tokens before their advertised
            # expiry. A 401 is pre-dispatch, so retrying cannot duplicate
            # a mutation. Never retry timeouts or other action failures.
            dispatching(False)
            if attempt:
                raise
            try:
                await link.authenticate(client, ctx, at=route)
            except transport.PeerError as exc:
                raise _RouteFailed(exc) from exc
        except transport.CONNECT_ERRORS as exc:
            # Raised only while opening the connection, before any byte of
            # the request was written.
            dispatching(False)
            raise _RouteFailed(exc) from exc
    raise AssertionError("unreachable")  # pragma: no cover


def _connect_level(exc: BaseException) -> bool:
    return isinstance(exc, (transport.PeerConnectFailed, *transport.CONNECT_ERRORS))


def _route_reason(exc: BaseException) -> str:
    """A short, user-facing reason one address failed."""
    if isinstance(exc, transport.PeerError) and exc.__cause__ is not None:
        exc = exc.__cause__  # authentication wraps the failure of its last attempt
    if isinstance(exc, httpx.ConnectTimeout):
        return "connection timed out"
    if isinstance(exc, httpx.ConnectError):
        text = str(exc).lower()
        if any(s in text for s in ("name or service", "name resolution", "nodename", "getaddrinfo",
                                   "no address associated", "errno -2", "errno -3", "errno 11001")):
            return "address lookup failed"
        if "refused" in text or "errno 111" in text or "10061" in text:
            return "connection refused"
        if "ssl" in text or "certificate" in text or "tls" in text:
            return "TLS handshake failed"
        if "unreachable" in text:
            return "network unreachable"
        return "connection failed"
    if isinstance(exc, httpx.TimeoutException):
        return "no answer in time"
    if isinstance(exc, httpx.HTTPError):
        return "connection dropped"
    if isinstance(exc, transport.PeerError):
        message = str(exc)
        if message.startswith("HTTP "):
            return " ".join(message.split(" ", 2)[:2])  # "HTTP 530": the tunnel is up, the worker is not
        return message[:80] or "unreachable"
    return "unexpected answer"


#: A tunnel or proxy in front of the peer answered that the worker behind it is down.
WORKER_DOWN_ROUTE_REASONS = frozenset({"HTTP 502", "HTTP 503", "HTTP 504", "HTTP 530"})

#: Route failures that mean the worker is off: nothing answered the connection,
#: or a tunnel answered for a worker behind it that is down.
OFFLINE_ROUTE_REASONS = WORKER_DOWN_ROUTE_REASONS | frozenset({
    "connection timed out", "connection refused", "network unreachable", "address lookup failed",
    "connection failed",
})


def _every_route_failed_with(exc: BaseException, reasons: frozenset) -> bool:
    """True when :func:`call` reached no route of the peer and every route's
    failure is one of ``reasons``. An auth or TLS refusal, a request that
    reached the peer (:class:`MaybeApplied`) and any other error never are."""
    failures = getattr(exc, "route_failures", ()) if type(exc) is RunnerUnreachable else ()
    return bool(failures) and all(_route_reason(f) in reasons for f in failures)


def peer_seems_off(exc: BaseException) -> bool:
    """Every route says the worker is off (asleep, shut down, or behind a
    tunnel with nothing answering). A failed connection alone is also what a
    peer that can dial us, but not be dialled, looks like."""
    return _every_route_failed_with(exc, OFFLINE_ROUTE_REASONS)


def log_peer_read_failure(log: logging.Logger, exc: BaseException, message: str, *args: Any) -> None:
    """Log a failed read from a peer: one INFO line when every route's tunnel
    or proxy said the worker behind it is down, a WARNING with the traceback
    for anything else (a connection failure may be one-way reachability)."""
    if _every_route_failed_with(exc, WORKER_DOWN_ROUTE_REASONS):
        log.info(message + ": %s", *args, exc)
    else:
        log.warning(message, *args, exc_info=exc)


def _names(ctx, device_id: str) -> tuple[str, str]:
    """Display names for the peer and this worker, best effort."""
    def name(dev: Optional[str], fallback: str) -> str:
        if not dev:
            return fallback
        try:
            row = store.get_member(dev)
            if row and row.get("name"):
                return str(row["name"])
        except Exception:  # noqa: BLE001 - the message must not fail
            pass
        try:
            member = ctx.member(dev)
            if member is not None and getattr(member, "name", None):
                return str(member.name)
        except Exception:  # noqa: BLE001
            pass
        return fallback
    return name(device_id, "the other worker"), name(getattr(ctx, "device_id", None), "this worker")


def _unreachable_message(peer: str, me: str, failures: List[BaseException], routes: int) -> str:
    reasons: List[str] = []
    for failure in failures:
        reason = _route_reason(failure)
        if reason not in reasons:
            reasons.append(reason)
    where = "on its only route" if routes == 1 else f"on all {routes} routes"
    return f"Couldn't reach {peer} from {me} ({' / '.join(reasons) or 'unreachable'} {where})."


async def refuse_incapable(device_id: str, session_id: Optional[str],
                           overrides: Optional[Dict[str, Any]] = None) -> None:
    """Raise ``ControlRefused`` when ``device_id`` does not report the
    capability of a gated provider row the session or ``overrides`` names
    (``provider_capability.session_refusal``, #1519). Every control action
    that wakes a session on another worker checks this before sending."""
    from app.core import provider_capability

    reason = await run_sync(provider_capability.session_refusal, device_id, session_id, overrides)
    if reason:
        raise ControlRefused(reason)


async def submit_turn(device_id: str, session_id: str, *, prompt: str, source: str = "user",
                      profile_id: Optional[str] = None, project_id: Optional[str] = None,
                      overrides: Optional[Dict[str, Any]] = None, payload: Optional[Dict[str, Any]] = None,
                      owner_send: bool = False, command_id: Optional[str] = None,
                      caller: Optional[str] = None, person_entered: bool = False,
                      received_at: Optional[float] = None) -> Dict[str, Any]:
    """Forward a turn to the session's owner device.

    ``owner_send`` states that this is the owner's own fresh message (the
    composer's send, queue or worktree start), so the owner honours the
    permission mode picked for it (see :func:`_turns`). Anything else runs in
    the session's current mode there.

    ``command_id`` makes the send safe to repeat: an owner that already has a
    turn with this id for the session answers with it instead of queueing the
    message again. An owner older than that ignores the field.

    ``caller`` is who sent the message, as this worker authenticated them
    (``session_modes.caller_of``) or as a held message's stamp recorded it.
    It travels apart from ``owner_send``: the owner stamps it on the turn,
    and a send without one keeps the no-project ceiling there (#641).

    ``person_entered`` states whether a person entered the text here (this
    worker's chat socket or worktree start said so, or the held message it
    replays was so admitted). Always sent, so the owner can tell "no" from a
    worker too old to say (``turns.UNSTATED_ENTRY_KEY``). Never in ``payload``:
    the owner drops the key from any payload.

    ``received_at`` is when this worker got the message. It travels as how long
    ago that was, because the two clocks may differ.

    A turn of a session that names a capability-gated provider row (its own
    or in ``overrides``) is refused here, with the reason, when the owner
    does not report that capability (#1519).
    """
    await refuse_incapable(device_id, session_id, overrides)
    body = {
        "session_id": session_id, "source": source, "prompt": prompt, "profile_id": profile_id,
        "project_id": project_id, "overrides": overrides, "payload": payload,
        "person_entered": person_entered is True,
    }
    if owner_send:
        body["owner_send"] = True
    if command_id:
        body["command_id"] = command_id
    if caller:
        body["caller"] = caller
    blob_ids = (payload or {}).get("upload_blob_ids")
    if blob_ids:
        from app.network import git
        try:
            body["uploads"] = await git.export_uploads(blob_ids)
        except ValueError as exc:
            raise ControlRefused(str(exc)) from exc
    if received_at:
        body["waited"] = max(0.0, time.time() - received_at)
    compact_first = bool((payload or {}).get("compact_first"))
    # A distinct action fails before admission on older peers. Sending the
    # flag through their ordinary `turns` action would silently skip compact,
    # admit the message, then leave this client unable to acknowledge it.
    try:
        return await call(device_id, "compact-first" if compact_first else "turns", body)
    except ControlRefused as exc:
        if compact_first and "Unknown control action" in str(exc):
            raise ControlRefused(
                "This worker needs an update to compact first. Send anyway or update the worker."
            ) from exc
        raise


# Speed is not relayed: the owner saves a sent speed pick and announces it to
# its own sockets in save order, but this reply can arrive after a newer pick
# made here, and pushing the older pair would undo it (and the next send would
# save it back over the newer one).
# An agent change is: a composer keeps its own unsent pick over a pushed one.
_OWNER_SETTING_KEYS = ("effort", "context_window", "profile_id", "agent_fixed")


async def announce_owner_settings(session_id: str, submitted: Any) -> None:
    """Push the run settings the owner announced for a forwarded send to THIS
    worker's open clients.

    The owner tells only its own sockets when it drops an outdated effort or
    context window (``turn_manager.submit_async``'s ``announced``). Without
    this, a composer open here kept showing the older level after the owner
    ran the turn on the saved one (#1609). The same ``session_updated`` push a
    picker change sends, so the composer adopts it as its pin. An owner too
    old to report them sends none, which changes nothing.
    """
    updates = submitted.get("session_updates") if isinstance(submitted, dict) else None
    if not isinstance(updates, dict):
        return
    updates = {k: updates[k] for k in _OWNER_SETTING_KEYS if k in updates}
    if not updates:
        return
    try:
        from app.core.sync_engine import sync_engine

        await sync_engine.broadcast_session_updated(
            session_id=session_id, updates=updates, source_device_id=None)
    except Exception:  # noqa: BLE001 — the turn is admitted either way.
        logger.warning("Could not announce the owner's run settings for %s", session_id, exc_info=True)


async def create_session(device_id: str, session: Dict[str, Any], turn: Optional[Dict[str, Any]],
                         uploads: Optional[list] = None) -> Dict[str, Any]:
    result = await call(device_id, "sessions", {"session": session, "turn": turn,
                                                **({"uploads": uploads} if uploads is not None else {})})
    if session.get("away_mode") and not (result or {}).get("away_mode"):
        # An owner from before Away travelled with the create drops it, so our
        # copy must not say the agent there works without asking.
        from app.db import database
        from app.db.async_database import run_sync
        await run_sync(database.set_session_run_binding, session["id"], away_mode=False)
    return result


async def interrupt(device_id: str, session_id: str, mode: str, *, stop_background: bool = False,
                    turn_id: Optional[str] = None, source: Optional[str] = None,
                    message_id: Optional[str] = None,
                    client_message_id: Optional[str] = None) -> Dict[str, Any]:
    body = {"session_id": session_id, "mode": mode, "stop_background": stop_background, "turn_id": turn_id}
    # The queued message a "send_now" is for. A worker from before this field
    # ignores it and interrupts the turn, which delivers the message too.
    body.update({key: value for key, value in (
        ("message_id", message_id), ("client_message_id", client_message_id)) if value})
    if source:
        # Who asked (the chat Stop, a usage limit), recorded on the owner's turn.
        body["source"] = source
    return await call(device_id, "interrupt", body)


async def answer_permission(device_id: str, *, request_id: str, session_id: str, decision: str,
                            remember: Optional[str], pattern: Optional[str], answered_by_device: Optional[str],
                            shown_scope: Optional[str] = None, owner_card: bool = False,
                            sender: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    # ``shown_scope``: what the answering surface showed of a watch confirmation
    # (permission_handler.scope_was_shown); the owner refuses an Allow without it.
    # ``owner_card``: this worker's chat socket authenticated the install owner.
    # ``sender``: who answered, as this worker authenticated them (:func:`_sender`).
    return await call(device_id, "permission", {
        "request_id": request_id, "session_id": session_id, "decision": decision, "remember": remember,
        "pattern": pattern, "answered_by_device": answered_by_device, "shown_scope": shown_scope,
        "owner_card": owner_card is True, "sender": sender})


async def answer_question(device_id: str, *, request_id: str, session_id: str, answers: Dict[str, Any],
                          answered_by_device: Optional[str], dismissed: bool, skipped: Optional[List[str]],
                          person_entered: Any = False,
                          sender: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Forward a question-card answer to the session's owner device.

    ``person_entered`` is whether the owner entered the answer here
    (``session_modes.person_entry`` of this worker's chat socket). Always
    sent, as :func:`submit_turn` sends it, so the owner can tell "no" from a
    worker too old to say. ``sender`` is who answered, as this worker
    authenticated them (:func:`_sender`).
    """
    return await call(device_id, "question", {
        "request_id": request_id, "session_id": session_id, "answers": answers,
        "answered_by_device": answered_by_device, "dismissed": dismissed, "skipped": skipped,
        "person_entered": person_entered is True, "sender": sender})


async def hydrate(device_id: str, session_id: str) -> Dict[str, Any]:
    return await call(device_id, "hydrate", {"session_id": session_id})


# ---------------------------------------------------------------------------
# Owner side (handlers behind /peer/control/{action})
# ---------------------------------------------------------------------------

def _rewind_handler():
    from app.api.rewind_owner import handle_rewind
    return handle_rewind


def _session_files_handler():
    from app.api.session_files import handle_session_files
    return handle_session_files


def _session_fork_handler():
    from app.api.sessions_fork import handle_fork
    return handle_fork


def _session_task_stop_handler():
    from app.api.task_stop_owner import handle_task_stop
    return handle_task_stop


def _session_swarm_cancel_handler():
    from app.api.task_stop_owner import handle_swarm_cancel
    return handle_swarm_cancel


def _session_paused_task_cancel_handler():
    from app.api.task_stop_owner import handle_paused_task_cancel
    return handle_paused_task_cancel


def _session_wake_cancel_handler():
    from app.api.task_stop_owner import handle_wake_cancel
    return handle_wake_cancel


def _session_git_handler():
    from app.api.git_owner import handle_session_git
    return handle_session_git


def _project_git_handler():
    from app.api.git_owner import handle_project_git
    return handle_project_git


def _git_state_handler():
    from app.network import git
    return git.handle_state


def _git_catalog_handler():
    from app.network import git
    return git.handle_catalog


def _git_op_handler():
    from app.network import git
    return git.handle_op


def _project_setup_handler():
    from app.core.project_setup import handle_control
    return handle_control


# Handlers that live in modules imported lazily (they pull in the session
# runtime). One table serves both dispatch and ``known_action`` so a new
# action cannot be reachable in one and unknown to the other.
def _orchestration_start_handler():
    from app.core.session_orchestration import handle_remote_start
    return handle_remote_start


def _orchestration_start_readback_handler():
    from app.core.session_orchestration import handle_remote_start_readback
    return handle_remote_start_readback


def _orchestration_report_handler():
    from app.core.session_orchestration import handle_remote_report
    return handle_remote_report


def _orchestration_report_forward_handler():
    from app.core.session_orchestration import handle_forwarded_report
    return handle_forwarded_report


def _orchestration_message_handler():
    from app.core.session_orchestration import handle_remote_message
    return handle_remote_message


def _orchestration_peers_handler():
    from app.core.session_orchestration import handle_peer_listing
    return handle_peer_listing


def _task_start_handler():
    from app.core.remote_task import handle_task_start
    return handle_task_start


def _task_report_handler():
    from app.core.remote_task import handle_task_report
    return handle_task_report


def _task_status_handler():
    from app.core.remote_task import handle_task_status
    return handle_task_status


def _scoped_task_stop_handler():
    from app.core.scoped_remote_stop import handle
    return handle


def _task_stop_handler():
    from app.core.remote_task import handle_task_stop
    return handle_task_stop


def _task_message_handler():
    from app.core.remote_task import handle_task_message
    return handle_task_message


def _task_approval_handler():
    from app.core.remote_task_approvals import handle_task_approval
    return handle_task_approval


def _task_approval_answer_handler():
    from app.core.remote_task_approvals import handle_task_approval_answer
    return handle_task_approval_answer


def _generation_handler():
    from app.network.generation import handle
    return handle


def _remote_usage_handler():
    from app.core.spending_limits import handle_remote_usage
    return handle_remote_usage


def _application_update_handler():
    from app.core.update_workers import peer_action
    return peer_action


def _handoff_handler():
    from app.network.handoff import handle
    return handle


def _session_move_handler():
    from app.core.session_handoff import handle_control
    return handle_control


def _session_active_handler():
    from app.network.session_active import handle
    return handle


def _session_delete_handler():
    from app.api.sessions import handle_delete
    return handle_delete


def _session_settle_dismiss_handler():
    from app.network.session_active import handle_dismiss
    return handle_dismiss


def _permission_mode_handler():
    from app.api.sessions_permissions import handle
    return handle


def _attach_project_handler():
    from app.api.sessions_attach import handle
    return handle


def _run_settings_handler():
    from app.api.sessions_permissions import handle_run_settings
    return handle_run_settings


def _fast_wait_handler():
    from app.api.sessions_permissions import handle_fast_wait
    return handle_fast_wait


def _away_mode_handler():
    from app.api.sessions_permissions import handle_away_mode
    return handle_away_mode


def _session_title_handler():
    from app.network.session_title import handle
    return handle


def _vault_access_handler():
    from app.network.vault_routing import handle
    return handle


def _app_logs_handler():
    from app.mcp.builtin_tools import handle_peer_app_logs
    return handle_peer_app_logs


def _vault_changed_handler():
    from app.network.vault_routing import handle_changed
    return handle_changed


def _queue_changed_handler():
    from app.network.queue_sync import handle_changed
    return handle_changed


def _projects_changed_handler():
    from app.network.project_catalog import handle_changed
    return handle_changed


def _terminal_handler():
    from app.network.terminal_relay import handle
    return handle


def _terminal_owner_handler():
    from app.network.terminal_relay import handle_owner
    return handle_owner


def _watches_handler() -> Any:
    from app.core.watch_placement import handle

    return handle


def _owner_agent_handler() -> Any:
    from app.core.owner_agent import handle

    return handle


def _computer_panel_handler():
    from app.api.computer_use import peer_action
    return peer_action


def _desktop_live_handler():
    from app.api.desktop_live import peer_action
    return peer_action


def _worker_settings_handler():
    from app.core.worker_settings import peer_action
    return peer_action


def _worker_sign_ins_handler():
    from app.core.worker_sign_ins import peer_action
    return peer_action


_LAZY_HANDLERS = {
    "desktop-live": _desktop_live_handler,
    "computer-panel": _computer_panel_handler,
    "worker-settings": _worker_settings_handler,
    "worker-sign-ins": _worker_sign_ins_handler,
    "watches": _watches_handler,
    "owner-agent": _owner_agent_handler,
    "terminal": _terminal_handler,
    "terminal-owner": _terminal_owner_handler,
    "app-logs": _app_logs_handler,
    # The Vault's control actions keep the names they had as "chat access":
    # workers on an older version still send and expect them.
    "chat-access": _vault_access_handler,
    "chat-access-changed": _vault_changed_handler,
    "run-settings": _run_settings_handler,
    "fast-wait": _fast_wait_handler,
    "permission-mode": _permission_mode_handler,
    "attach-project": _attach_project_handler,
    "away-mode": _away_mode_handler,
    "session-title": _session_title_handler,
    "session-active": _session_active_handler,
    "session-delete": _session_delete_handler,
    "session-settle-dismiss": _session_settle_dismiss_handler,
    "handoff": _handoff_handler,
    "session-move": _session_move_handler,
    "application-update": _application_update_handler,
    "orchestration-start": _orchestration_start_handler,
    "orchestration-start-readback": _orchestration_start_readback_handler,
    "orchestration-report": _orchestration_report_handler,
    "orchestration-report-forward": _orchestration_report_forward_handler,
    "orchestration-message": _orchestration_message_handler,
    "orchestration-peers": _orchestration_peers_handler,
    "task-start": _task_start_handler,
    "task-report": _task_report_handler,
    "task-status": _task_status_handler,
    "task-stop": _task_stop_handler,
    "task-stop-scoped": _scoped_task_stop_handler,
    "task-message": _task_message_handler,
    "task-approval": _task_approval_handler,
    "task-approval-answer": _task_approval_answer_handler,
    REMOTE_USAGE_ACTION: _remote_usage_handler,
    "generation": _generation_handler,
    "rewind": _rewind_handler,
    "session-fork": _session_fork_handler,
    "session-git": _session_git_handler,
    "session-files": _session_files_handler,
    # The "x" on one running task of a chat this worker runs.
    "session-task-stop": _session_task_stop_handler,
    "session-swarm-cancel": _session_swarm_cancel_handler,
    "session-paused-task-cancel": _session_paused_task_cancel_handler,
    "session-wake-cancel": _session_wake_cancel_handler,
    "project-git": _project_git_handler,
    "git-state": _git_state_handler,
    "git-catalog": _git_catalog_handler,
    "projects-changed": _projects_changed_handler,
    "queue-changed": _queue_changed_handler,
    "git-op": _git_op_handler,
    "project-setup": _project_setup_handler,
}


async def handle(action: str, body: Dict[str, Any], *, from_device: str) -> Dict[str, Any]:
    loader = _LAZY_HANDLERS.get(action)
    handler = loader() if loader is not None else _HANDLERS.get(action)
    if handler is None:
        raise UnknownControlAction(action)
    return await handler(body, from_device)


def known_action(action: str) -> bool:
    return action in _HANDLERS or action in _LAZY_HANDLERS


def _require_owned(session_id: str) -> Dict[str, Any]:
    from app.db import database
    row = database.get_session(session_id)
    if row is None:
        raise LookupError("Unknown session")
    if owner_of(row) is not None:
        raise PermissionError("This worker does not own the session")
    return row


def _valid_permission_mode(value: Any) -> Optional[str]:
    from app.api.voice_context import VALID_PERMISSION_MODES
    if value in (None, ""):
        return None
    if not isinstance(value, str) or value not in VALID_PERMISSION_MODES:
        raise ValueError("Invalid permission_mode")
    return value


def _valid_branch(value: Any) -> Optional[str]:
    if value in (None, ""):
        return None
    if not isinstance(value, str) or len(value) > 255 or not _BRANCH_RE.match(value):
        raise ValueError("Invalid branch name")
    return value


#: Upper bound for a forwarded context window; real choices are at most 1M.
_MAX_CONTEXT_WINDOW = 10_000_000


def _turn_overrides(raw: Any) -> Optional[Dict[str, Any]]:
    """Only the run settings the local WebSocket composer sends: model,
    permission mode, effort, speed (``fast`` and ``speed``) and context window
    (with its acknowledged base).

    Anything else — ``cwd`` and ``worktree_info`` above all — is dropped so a
    member cannot run the owner's agent outside the session's checkout. The
    context window has no other way to the owner (effort and fast mode also
    travel through ``run-settings``), so a window picked mid-chat on another
    device must ride the turn; ``query_options`` then keeps it only when the
    session's model offers it.

    The speed rides for the same reason: a model switch and the tier picked
    with it are sent together, and the owner applies them together (its wire
    sends Ultrafast only where the bound row offers it). An unknown tier is
    dropped.

    The effort rides too, as it does on a local send: a running turn takes a
    message at its next tool boundary only when the message names the same
    effort (``SessionRuntime._steer_refusal``), so without it a message from
    another device waited out any turn sent with one. An effort this worker
    does not know is dropped, as every effort was before, never refused.

    The workspace folder list (``workspace_project_ids``) is dropped on
    purpose: carrying it would let another device choose which folders this
    worker's agent may read. A turn without one keeps the chat's folders — the
    session's stored set when it runs, the live turn's when it is steered in.
    """
    if not isinstance(raw, dict):
        return None
    overrides: Dict[str, Any] = {}
    model = raw.get("model")
    if isinstance(model, str) and model.strip():
        overrides["model"] = model.strip()[:200]
    permission_mode = _valid_permission_mode(raw.get("permission_mode"))
    if permission_mode:
        overrides["permission_mode"] = permission_mode
    from app.core.generation_options import VALID_EFFORTS
    effort = raw.get("effort")
    if isinstance(effort, str) and effort in VALID_EFFORTS:
        overrides["effort"] = effort
        # The effort the sending client last saw saved (null: Auto), so the
        # owner can tell an outdated level from a pick (turn_manager.EFFORT_BASE).
        if "effort_base" in raw:
            base = raw["effort_base"]
            if base is None or (isinstance(base, str) and base in VALID_EFFORTS):
                overrides["effort_base"] = base
    if isinstance(raw.get("fast"), bool):
        overrides["fast"] = raw["fast"]
    from app.core.model_speed import normalize_speed
    speed = normalize_speed(raw.get("speed"))
    if speed:
        overrides["speed"] = speed
    context_window = raw.get("context_window")
    if context_window is not None:
        if type(context_window) is not int or not 0 < context_window <= _MAX_CONTEXT_WINDOW:
            raise ValueError("Invalid context_window")
        overrides["context_window"] = context_window
        # The pin the sending client last saw, so the owner can tell an
        # outdated window from a pick (turn_manager.CONTEXT_WINDOW_BASE).
        base = raw.get("context_window_base")
        if type(base) is int and 0 <= base <= _MAX_CONTEXT_WINDOW:
            overrides["context_window_base"] = base
    return overrides or None


#: Sources a forwarded turn may claim as the owner's own fresh send.
_OWNER_SEND_SOURCES = frozenset({"user", "queue", "worktree"})


#: Serialises the duplicate check and the enqueue of a forwarded turn that
#: names a ``command_id``, so a resend racing its first copy is still dropped.
#: Made for the running loop on first use.
_turn_command_lock: Optional[asyncio.Lock] = None
_turn_command_loop: Optional[asyncio.AbstractEventLoop] = None


def _command_lock() -> asyncio.Lock:
    global _turn_command_lock, _turn_command_loop
    loop = asyncio.get_running_loop()
    if _turn_command_lock is None or _turn_command_loop is not loop:
        _turn_command_lock, _turn_command_loop = asyncio.Lock(), loop
    return _turn_command_lock


def _command_id(body: Dict[str, Any]) -> Optional[str]:
    value = body.get("command_id")
    return value if isinstance(value, str) and 0 < len(value) <= 200 else None


async def _turns(body: Dict[str, Any], from_device: str) -> Dict[str, Any]:
    waited = body.get("waited")
    received_at = time.time() - (waited if isinstance(waited, (int, float)) and 0 <= waited < 3600 else 0)
    command_id = _command_id(body)
    if command_id is None:
        return await _submit_forwarded_turn(body, from_device, None, received_at)
    async with _command_lock():
        from app.db import turns as turns_db
        session_id = str(body.get("session_id") or "")
        _require_owned(session_id)
        existing = await run_sync(turns_db.get_turn_by_command, session_id, command_id)
        if existing is not None:
            # A resend after the first copy's reply was lost: it already ran or waits.
            result = {"turn_id": existing["id"], "session_id": session_id, "duplicate": True}
            if (existing.get("payload") or {}).get("compact_before_turn_id"):
                result["compact_turn_id"] = existing["payload"]["compact_before_turn_id"]
            return result
        return await _submit_forwarded_turn(body, from_device, command_id, received_at)


def _forwarded_entry(stated_entry: Any, body: Dict[str, Any]) -> Any:
    """The ``person_entered`` of a forwarded turn: the sending worker's stated
    bool, with a send it stamped as the agent browser's preview link keeping
    that reason (``turns.ENTRY_PREVIEW``, never a pass)."""
    if stated_entry is True:
        return True
    from app.core.session_modes import CALLER_PREVIEW
    if _forwarded_caller(body) == CALLER_PREVIEW:
        from app.db.turns import ENTRY_PREVIEW
        return ENTRY_PREVIEW
    return False


def _forwarded_caller(body: Dict[str, Any]) -> Optional[str]:
    """The caller a forwarded turn states, when it is one this build knows.

    Only the top-level field counts. It reaches this handler only over the
    worker-authenticated peer channel (``/peer/control``), from the worker
    that authenticated the sender; a stamp inside ``overrides`` is dropped
    by :func:`_turn_overrides`, so no message body sets it (#641).
    """
    from app.core.session_modes import CALLERS
    caller = body.get("caller")
    return caller if isinstance(caller, str) and caller in CALLERS else None


async def _submit_forwarded_turn(body: Dict[str, Any], from_device: str,
                                 command_id: Optional[str], received_at: Optional[float] = None) -> Dict[str, Any]:
    from app.core import turn_manager
    session_id = str(body.get("session_id") or "")
    row = _require_owned(session_id)
    # Every sender names the turn's source (``submit_turn`` always does). A
    # body without one is refused, never read as the owner typing ("user").
    source = body.get("source")
    if not isinstance(source, str) or not source:
        raise ValueError("source is required")
    payload = dict(body.get("payload") or {})
    from app.core import session_handoff
    if session_handoff.drop_resume(session_id, payload):
        # An agent hand-off's resume (#2012) never restarts a chat the owner
        # stopped here; their next message is the newer instruction.
        logger.info("Dropped the hand-off resume of %s: the chat is stopped", session_id)
        return {"turn_id": None, "session_id": session_id, "dropped": "stopped"}
    blob_ids = payload.get("upload_blob_ids") or []
    uploads = body.get("uploads") or []
    if blob_ids or uploads:
        if (not isinstance(blob_ids, list) or not isinstance(uploads, list)
                or len(blob_ids) > 50 or len(blob_ids) != len(uploads)
                or any(not isinstance(blob_id, str) for blob_id in blob_ids)
                or any(not isinstance(record, dict) or not isinstance(record.get("id"), str) for record in uploads)
                or len(set(blob_ids)) != len(blob_ids)
                or {record.get("id") for record in uploads} != set(blob_ids)):
            raise ValueError("Invalid upload transfer")
        from app.network import git
        await run_sync(git.import_uploads, session_id, uploads)
    # Plain paths may be steered before runtime preparation. References must
    # stay queued until the owner resolves their immutable event identity.
    if not payload.get("upload_references") and (payload.get("upload_paths") or blob_ids):
        from app.core import upload_transfer
        await run_sync(upload_transfer.validate_turn_uploads, payload, row)
    payload.setdefault("forwarded_by_device", from_device)
    # Whether a person entered it, as the sending worker's own admission said.
    # The peer channel is worker-authenticated (only the owner's paired
    # workers reach it), and the key never travels inside ``payload``
    # (enqueue drops it there). A sender too old to state it is marked, so a
    # guarded row refuses it with "update that worker", not as automatic.
    stated_entry = body.get("person_entered")
    if not isinstance(stated_entry, bool):
        from app.db import turns as entry_keys
        payload[entry_keys.UNSTATED_ENTRY_KEY] = True
    # Forwarded turns bypass the chat WebSocket's first-message title backfill.
    # Only the owner can persist a title that survives catalog replication.
    prompt = body.get("prompt")
    if source in {"user", "worktree"} and isinstance(prompt, str) and not (row.get("title") or "").strip():
        from app.core.session_title import derive_session_title
        from app.db import database
        title = derive_session_title(prompt, [
            p for p in payload.get("upload_paths") or [] if isinstance(p, str)])
        if title:
            await run_sync(database.update_session, session_id=session_id, title=title)
            from app.core.sync_engine import sync_engine
            await sync_engine.broadcast_session_updated(
                session_id=session_id, updates={"title": title}, source_device_id=None)
    # Read BEFORE submit, as the local send path does: submit's kick does not
    # make a turn live synchronously.
    from app.db import turns as turns_db
    had_live = await run_sync(turns_db.get_live_turn, session_id) is not None
    # Run settings this send pushed to this worker's clients (an outdated
    # effort or window it dropped). The sender's clients are not ours, so they
    # go back in the reply for the sending worker to push (#1609).
    announced: Dict[str, Any] = {}
    turn_id = await turn_manager.submit_async(
        session_id, source, prompt=prompt,
        profile_id=body.get("profile_id"), project_id=row.get("project_id") or None,
        overrides=_turn_overrides(body.get("overrides")),
        # A per-message mode counts only when the sending worker states this is
        # the owner's own send, of a kind the owner sends. A wake, a peer
        # message or a sender that predates the statement runs in the
        # session's current mode.
        explicit_permission=body.get("owner_send") is True and source in _OWNER_SEND_SOURCES,
        payload=payload or None, command_id=command_id,
        person_entered=_forwarded_entry(stated_entry, body),
        received_at=received_at,
        # Who sent it, as the sending worker authenticated them or a held
        # message recorded it (#641). A turn without one, or from a sender too
        # old to say, is stamped unknown and keeps the no-project ceiling.
        caller=_forwarded_caller(body),
        announced=announced)
    held = str(turn_id or "").startswith(session_handoff.HELD_PREFIX)
    waiting = bool(held or had_live or payload.get("compact_first"))
    if waiting:
        # It waits here: show it to everyone who has the chat open, on this
        # worker and the others, as a local send does.
        from app.core.session_runtime import _broadcast_queue_after_start
        await _broadcast_queue_after_start(session_id)
    if held:
        return {"turn_id": turn_id, "session_id": session_id,
                "compact_turn_id": None, "held": True, "waiting": True}
    if had_live and not payload.get("compact_first"):
        # A message sent from another device while this worker's turn runs
        # gets the same mid-turn delivery as a local send: steered in at the
        # next tool boundary. Without this it sat "Not seen yet" until the turn
        # ended or the owner pressed Interrupt, which cancels the running tool.
        from app.core.session_runtime import try_steer_pending
        await try_steer_pending(session_id)
    result = {"turn_id": turn_id, "session_id": session_id}
    if waiting:
        result["waiting"] = True
    if announced:
        result["session_updates"] = announced
    if payload.get("compact_first"):
        queued = await run_sync(turns_db.get_turn, turn_id)
        result["compact_turn_id"] = queued["payload"]["compact_before_turn_id"]
    return result


async def _sessions(body: Dict[str, Any], from_device: str) -> Dict[str, Any]:
    from app.db import database
    from app.db.async_database import run_sync
    session = dict(body.get("session") or {})
    session_id = str(session.get("id") or "")
    if not session_id:
        raise ValueError("session.id is required")
    from app.core.session_modes import reserved_work_session_id

    if reserved_work_session_id(session_id):
        # Reserved for the run engine's own work sessions; refused before the
        # existing-row lookup so a peer cannot open one either.
        raise ValueError("Session ids under 'watch-work-' are reserved for background work runs")
    allowed = {"profile_id", "project_v2_id", "title", "model", "effort", "permission_mode",
               "context_window", "fast", "speed", "mode", "hidden", "away_mode"}
    fields = {k: v for k, v in session.items() if k in allowed}
    profile_id = fields.pop("profile_id", None) or "default"
    # The session keeps the API key that started it on the member (api_users
    # replicate), so this row, which is the one every device mirrors, says the
    # same. A key that has not reached this worker is refused.
    requested_api_user = session.get("api_user_id")
    requested_api_user = requested_api_user if isinstance(requested_api_user, str) and requested_api_user else None
    if "hidden" in fields:
        fields["hidden"] = bool(fields["hidden"])
    if "permission_mode" in fields:
        fields["permission_mode"] = _valid_permission_mode(fields["permission_mode"])
    from app.core.away_mode import picked_away
    fields["away_mode"] = picked_away(fields.get("away_mode"))
    branch = _valid_branch(session.get("branch"))
    label = session.get("provenance_owner")
    label = label if isinstance(label, str) and label else None

    def _create():
        existing = database.get_session(session_id)
        if existing is not None:
            return existing
        if database.get_profile(profile_id) is None:
            raise ValueError(f"Unknown profile: {profile_id}")
        api_user_id = requested_api_user
        if api_user_id and database.get_api_user(api_user_id, include_removed=True) is None:
            raise ValueError("The API key this session is for is not known on this worker yet")
        create_fields = dict(fields)
        if create_fields.get("context_window"):
            # A window the model does not offer is ignored, never stamped as
            # the new chat's pin (the picker's check).
            from app.core.model_registry import offered_context_window
            create_fields["context_window"] = offered_context_window(
                {**create_fields, "profile_id": profile_id}, create_fields["context_window"])
        row = database.create_session(session_id=session_id, profile_id=profile_id, project_id=None,
                                      branch=branch, is_active=True, api_user_id=api_user_id, **create_fields)
        if label and stamp_provenance(session_id, label):
            row = database.get_session(session_id) or row
        return row

    row = await run_sync(_create)
    _require_owned(session_id)
    # A retry may find an existing row left unbound by an older worker.
    if branch and (row.get("branch") != branch or row.get("project_v2_id") != session.get("project_v2_id")):
        await run_sync(database.set_session_branch, session_id, branch, session.get("project_v2_id"))
    if body.get("uploads"):
        from app.network import git
        await run_sync(git.import_uploads, session_id, body["uploads"])
    result = {"session_id": row["id"], "owner_device_id": row.get("owner_device_id"),
              "away_mode": bool(row.get("away_mode"))}
    turn = body.get("turn")
    if turn:
        result["turn"] = await _turns({**turn, "session_id": session_id}, from_device)
    # Coalesce with the post-commit wake and cover retries that wrote nothing.
    # The owner row is durable; checkout need not wait for catalog replication.
    transport.request_scan(["sessions"], session_ids=[session_id])
    return result


def stamp_provenance(session_id: str, label: Any) -> bool:
    """Label who started a chat this worker just created for a peer (#1877).

    Set once, when this worker creates the chat it will run. A later copy
    never labels it (#1873); this worker publishes the label to the mirrors.
    Returns whether the label was written. Blocking.
    """
    from app.db import mobile_tool_identity
    from app.db.base import get_db
    if not isinstance(label, str) or not label:
        return False
    if mobile_tool_identity.mirrored({"id": session_id, "provenance_owner": label}) is None:
        return False
    with get_db() as conn:
        conn.cursor().execute("UPDATE sessions SET provenance_owner = %s WHERE id = %s",
                              (label, session_id))
    return True


async def _interrupt(body: Dict[str, Any], from_device: str) -> Dict[str, Any]:
    from app.core.query_session_lifecycle import interrupt_owned_session
    session_id = str(body.get("session_id") or "")
    _require_owned(session_id)
    source = body.get("source")
    source = source[:64] if isinstance(source, str) and source else None
    return await interrupt_owned_session(session_id, str(body.get("mode") or "stop"),
                                         stop_background=bool(body.get("stop_background")),
                                         turn_id=body.get("turn_id") or None, source=source,
                                         message_id=body.get("message_id") or None,
                                         client_message_id=body.get("client_message_id") or None)


# Compatibility only for older peers that still poll or send terminal-task stops.
# Remove these shims once those peers have upgraded; never stop pending work here.
def _require_terminal_child(body: Dict[str, Any], from_device: str) -> str:
    from app.db import remote_tasks
    from app.core.remote_task import _require_worker_member

    _require_worker_member(from_device)
    child_id = str(body.get("task_id") or "")
    _require_owned(child_id)
    child = remote_tasks.get_child(child_id)
    if not child or child["parent_device_id"] != from_device:
        raise PermissionError("Only the worker that started this child may stop it.")
    return child_id


async def _terminal_task_stop_state(body: Dict[str, Any], from_device: str) -> Dict[str, Any]:
    await run_sync(_require_terminal_child, body, from_device)
    return {"eligible": False}


async def _terminal_task_stop(body: Dict[str, Any], from_device: str) -> Dict[str, Any]:
    child_id = await run_sync(_require_terminal_child, body, from_device)
    return {"ok": False, "kind": "agent", "task_id": child_id, "detail": "stop target changed"}


def _sender(body: Dict[str, Any]) -> Dict[str, Any]:
    """Who gave a forwarded answer, as the sending worker authenticated them.
    Empty when it names nobody: the answer is then the chat's key's, if it has
    one (``api_user_scope.turn_api_user_id``)."""
    stated = body.get("sender")
    return {key: stated[key] for key in ("user_id", "api_user_id")
            if isinstance(stated.get(key), str)} if isinstance(stated, dict) else {}


async def _permission(body: Dict[str, Any], from_device: str) -> Dict[str, Any]:
    from app.core.permission_handler import permission_handler
    session_id = str(body.get("session_id") or "")
    _require_owned(session_id)
    result = await permission_handler.respond(
        request_id=str(body.get("request_id") or ""), session_id=session_id, decision=body.get("decision"),
        remember=body.get("remember"), pattern=body.get("pattern"),
        answered_by_device=from_device,
        shown_scope=body.get("shown_scope") if isinstance(body.get("shown_scope"), str) else None,
        owner_card=body.get("owner_card") is True, sender=_sender(body))
    return {"result": result}


async def _question(body: Dict[str, Any], from_device: str) -> Dict[str, Any]:
    from app.core.user_question_handler import user_question_handler
    session_id = str(body.get("session_id") or "")
    _require_owned(session_id)
    # Whether the owner entered the answer, as the answering worker stated it
    # (the peer channel is worker-authenticated). A worker too old to state it
    # is unstated, so a guarded row answers "update that worker".
    stated_entry = body.get("person_entered")
    from app.db.turns import ENTRY_UNSTATED
    result = await user_question_handler.respond(
        request_id=str(body.get("request_id") or ""), session_id=session_id, answers=body.get("answers") or {},
        answered_by_device=from_device, dismissed=bool(body.get("dismissed")),
        skipped=body.get("skipped"),
        person_entered=stated_entry if isinstance(stated_entry, bool) else ENTRY_UNSTATED,
        sender=_sender(body))
    return {"success": bool(result)}


async def _hydrate(body: Dict[str, Any], from_device: str) -> Dict[str, Any]:
    from app.db.async_database import run_sync
    from app.network import catalog
    session_id = str(body.get("session_id") or "")
    _require_owned(session_id)
    published = await run_sync(catalog.hydrate, session_id)
    return {"published": published}


async def _queue_view(body: Dict[str, Any], from_device: str) -> Dict[str, Any]:
    """Read-only queue projection; never materialize peer turns on a mirror."""
    from app.api.chat_ws_handler import _v2_queue_view, _v2_peer_queue_view

    session_id = str(body.get("session_id") or "")
    await run_sync(_require_owned, session_id)
    queue = await run_sync(_v2_queue_view, session_id)
    peers = await run_sync(_v2_peer_queue_view, session_id)
    # A move during the read invalidates this worker's authority.
    await run_sync(_require_owned, session_id)
    if queue or peers:
        from app.network import queue_sync
        queue_sync.note_read(session_id)
    return {"queue_status": "available", "queued_messages": queue,
            "pending_peer_messages": peers}


async def _queue_remove(body: Dict[str, Any], from_device: str) -> Dict[str, Any]:
    """Same owner authority as queue-view; never adjudicate on a mirror."""
    from app.api.chat_ws_handler import ChatWebSocketHandler, _valid_client_message_id
    from app.api.sessions_permissions import refuse_owners_worker

    session_id = str(body.get("session_id") or "")
    await run_sync(refuse_owners_worker, _sender(body), await run_sync(_require_owned, session_id))
    command_id = body.get("client_message_id")
    if command_id is not None and not _valid_client_message_id(command_id):
        raise ValueError("Invalid client message id")

    class RemovalSender(ChatWebSocketHandler):
        async def send_json(self, frame):
            if frame.get("type") == "queued_message_removal":
                self.removal = frame

    sender = RemovalSender(None, None, None, None, None)
    sender.removal = None
    await sender._remove_local_queued_message(body, session_id)
    if sender.removal is None:
        raise ValueError("Cancellation was not confirmed")
    return {"removal": sender.removal}


_HANDLERS = {
    "queue-view": _queue_view,
    "queue-remove": _queue_remove,
    "turns": _turns,
    "compact-first": _turns,
    "sessions": _sessions,
    "interrupt": _interrupt,
    "terminal-task-stop-state": _terminal_task_stop_state,
    "terminal-task-stop": _terminal_task_stop,
    "permission": _permission,
    "question": _question,
    "hydrate": _hydrate,
}


# ---------------------------------------------------------------------------
# Fork on offline
# ---------------------------------------------------------------------------

def fork_here(session_id: str, *, title: Optional[str] = None, api_user_id: Optional[str] = None,
              creator: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """New local session seeded with the mirrored transcript; the original is untouched.

    ``creator`` is the paired device that forked (``request_principal``):
    the copy is its chat and records it, as the chat socket records the
    chats it creates (#1877). None for the owner login or an API key.
    """
    import uuid
    from app.db import database
    from app.db.base import get_cursor, transaction
    from app.network import catalog
    from app.core.model_speed import stored_pair
    from app.core.api_user_scope import fork_settings
    original = database.get_session(session_id)
    if original is None:
        raise LookupError("Unknown session")
    original = fork_settings(original, api_user_id)
    from app.api.sessions_fork import _discard_fork_checkout
    context_text = catalog.transcript_text(session_id)
    new_id = str(uuid.uuid4())
    checkout = _fork_here_checkout(original, new_id)
    bound = ({"project_v2_id": checkout.project_v2_id, "worktree_branch": checkout.branch,
              "worktree_path": checkout.path} if checkout is not None
             else {"project_v2_id": original.get("project_v2_id")})
    try:
        with transaction() as txn:
            database.create_session(
                session_id=new_id, profile_id=original.get("profile_id") or "default", project_id=None,
                title=title or f"{original.get('title') or 'Session'} (forked)", api_user_id=api_user_id,
                parent_session_id=session_id, is_active=True, model=original.get("model"),
                effort=original.get("effort"), permission_mode=original.get("permission_mode"),
                owner_permission_mode=original.get("owner_permission_mode"),
                context_window=original.get("context_window"), **stored_pair(prior=original),
                mode=original.get("mode"), **bound,
                _conn=txn)
            # The copy carries the transcript, so it keeps the Google fence's
            # fact; a failed read fails the whole fork.
            get_cursor(txn).execute(
                "UPDATE sessions SET google_data_at = (SELECT p.google_data_at FROM sessions p WHERE p.id = %s) "
                "WHERE id = %s", (session_id, new_id))
            if creator:
                from app.db import mobile_tool_identity
                mobile_tool_identity.bind(new_id, creator, new=True, conn=txn)
            if context_text:
                database.add_session_message(
                    session_id=new_id, role="user", content=(
                        "Context from the original session, which ran on another device:\n\n" + context_text),
                    metadata={"forked_from": session_id, "forked_context": True}, _conn=txn)
    except BaseException:
        _discard_fork_checkout(checkout)
        raise
    return {"session_id": new_id, "parent_session_id": session_id, "context_chars": len(context_text)}


def _fork_here_checkout(original: Dict[str, Any], new_id: str):
    """The copy's own worktree, like every fork's (``sessions_fork._fork_checkout``).

    The owner is offline, so its branch and uncommitted work may not exist
    here: the copy starts at the commit this worker's checkout of the project
    has (not a newer fetched one), never inside it. ``None`` when this worker
    has no checkout of it (as before); a 409 when one cannot be made.
    """
    from app.api.sessions_fork import _fork_checkout
    local = {**original, "worktree_id": None, "worktree_path": None, "worktree_branch": None, "branch": None}
    checkout, _parent_path = _fork_checkout(local, new_id)
    return checkout

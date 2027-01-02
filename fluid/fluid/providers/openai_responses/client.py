"""OpenAI Responses API client (API key OR Codex-subscription OAuth).

httpx streaming POST, same shape as ``AnthropicClient``. Two auth modes:

  * ``api_key`` (arg or ``OPENAI_API_KEY``) → ``Authorization: Bearer`` against
    ``https://api.openai.com/v1/responses`` (the default ``base_url``).
  * an ``auth`` object (the Codex OAuth hook, :class:`codex_oauth.CodexAuth`)
    implementing ``async get_access_token()`` + ``async on_401(rejected_token)`` and optionally
    exposing ``account_id`` — used instead of ``api_key``, with a single retry on
    401 (``on_401`` refreshes the rotated token) and the ``chatgpt-account-id``
    header attached. Point ``base_url`` at the Codex backend
    (``https://chatgpt.com/backend-api/codex/responses``) for subscription auth.

Routing identity on the Codex backend is chosen with
``FLUID_RESPONSES_ROUTING_ARM`` or the ``routing_arm`` argument. When neither
names an arm, the default depends on the endpoint: ``B`` on the Codex backend,
``A`` everywhere else.

  * ``A`` (default off the Codex backend): the body's ``prompt_cache_key``
    only. Setting ``FLUID_RESPONSES_ROUTING_ARM=A`` on the Codex backend
    restores the wire this client sent before arm B became the default, byte
    for byte.
  * ``B`` (default on the Codex backend): A plus the Codex identity headers.
    ``session-id`` is the ``prompt_cache_key`` (the fluid session id unless
    the host overrides it), ``thread-id`` is the loop's session id for its
    role, and ``x-client-request-id`` repeats ``thread-id``, as Codex sends it
    (its request id is the thread id). For the main role all three equal the
    ``prompt_cache_key``. It is the default because the Codex source says
    ChatGPT derives cache affinity from the Responses ``session-id`` header,
    and production sessions under arm A all shared one route hash and read
    nothing from cache on most calls sent under 30 seconds apart.
  * ``C``: B plus ``x-codex-turn-state``: the token the first response of a
    turn returns is replayed on every later request of that turn, retries
    included, and dropped when the turn changes. It lives in the request's
    ``WireState`` (one per loop and role), never on this client. It is the
    next arm to measure live.
  * ``D``: B plus a prewarm at turn start. The documented prewarm,
    ``response.create`` with ``generate: false``, exists only in the Responses
    WebSocket mode; this client speaks HTTP SSE, so the hook logs and sends
    nothing.

``FLUID_RESPONSES_ROUTING_HINT`` (off by default; ``1``, ``true`` or ``yes``
turns it on) adds ``x-codex-routing-hint: model=<slug>[;tier=<tier>]`` under
arms B-D on the Codex backend, as Codex's ``build_routing_hint_header`` does.
Nothing ties it to the observed misses; it exists for a later A/B. See
``fluid/docs/openai-cache.md`` for the live check.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator
from typing import Protocol, runtime_checkable

import httpx

from fluid.audio import CHATGPT_AUDIO_MODEL
from fluid.providers._trace import trace_request

from fluid.providers._retry import RetryPolicy
from fluid.providers._sse import KEEPALIVE_EVENT, sse_events
from fluid.providers._transport import (
    DEFAULT_FIRST_BYTE_TIMEOUT_S,
    DEFAULT_STREAM_DEADLINE_S,
    FirstByteTimeout,
    InjectedClientMixin,
    StreamDiagnostics,
    StreamDeadlineExceeded,
    deadline_error_payload,
    first_byte_note,
    header_secrets,
    is_closed_client_error,
    open_stream,
    redact_errors,
    refusal_payload,
    refusal_retry_payload,
    truncated_stream_payload,
    with_deadline,
)
from fluid.providers.base import (
    TURN_MARKER_KEY,
    ErrorClass,
    ProviderCaps,
    ProviderRequest,
    StreamChunk,
    WireState,
)
from fluid.providers.openai_responses.pricing import estimate_cost as _estimate_cost
from fluid.providers.openai_responses.serialize import (
    LONG_BACKOFF_FLOOR_S,
    ResponsesStreamNormalizer,
    build_request_body,
    classify_error as _classify_error,
)

API_URL = "https://api.openai.com/v1/responses"
CODEX_RESPONSES_URL = "https://chatgpt.com/backend-api/codex/responses"

ROUTING_ARM_ENV = "FLUID_RESPONSES_ROUTING_ARM"
ROUTING_ARMS = frozenset("ABCD")
ROUTING_HINT_ENV = "FLUID_RESPONSES_ROUTING_HINT"
ROUTING_HINT_HEADER = "x-codex-routing-hint"
_TRUTHY = frozenset(("1", "true", "yes"))
TURN_STATE_HEADER = "x-codex-turn-state"
# Response headers that carry usage-limit and quota state: the Codex
# backend's x-codex-* family (plan, primary/secondary window use and reset,
# credits), which Codex parses into its rate-limit snapshot, and the public
# API's x-ratelimit-* family. Logged at debug level for experiment E1.
_QUOTA_HEADER_PREFIXES = ("x-codex-", "x-ratelimit-")
# Seconds an accepted response may send nothing, or nothing but heartbeats
# (after its own response.created), before it is abandoned and re-sent. The
# backend has been seen holding such a request for ~180 s and then failing it
# with server_error, after which the re-sent request answered at once (#1992).
DEFAULT_PRE_CONTENT_HEARTBEAT_BUDGET_S = 90.0
# Data events that only restate that the response exists; they are not a sign
# the model started work, so they leave the heartbeat-only budget running.
_PRE_CONTENT_IDLE_EVENTS = frozenset(
    ("response.created", "response.in_progress", "response.queued")
)

log = logging.getLogger(__name__)


def resolve_routing_arm(value: str | None, default: str = "A") -> str:
    """The routing arm named by ``value``; ``default`` when unset or unknown."""
    arm = (value or "").strip().upper()
    if not arm:
        return default
    if arm not in ROUTING_ARMS:
        log.warning(
            "%s=%r is not one of A, B, C, D; using %s", ROUTING_ARM_ENV, value, default
        )
        return default
    return arm


def _is_codex_url(base_url: str | None) -> bool:
    """True for the ChatGPT/Codex responses URL (see ``_is_codex_backend``)."""
    return base_url == CODEX_RESPONSES_URL or "chatgpt.com" in (base_url or "")


@runtime_checkable
class ResponsesAuth(Protocol):
    """The Codex OAuth hook the client accepts in place of an api key."""

    account_id: str | None

    async def get_access_token(self) -> str: ...
    # ``rejected_token`` is the access token the refused request carried, so
    # a late 401 for a token that was already renewed does not renew again.
    async def on_401(self, rejected_token: str | None = None) -> None: ...


class OpenAIResponsesClient(InjectedClientMixin):
    name = "openai_responses"
    _client_log, _client_label = log, "openai_responses"
    caps = ProviderCaps(
        stateful_reasoning=True,
        explicit_cache_breakpoints=False,
    )

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str = API_URL,
        auth: ResponsesAuth | None = None,
        timeout: float = 600.0,
        stream_deadline: float | None = DEFAULT_STREAM_DEADLINE_S,
        first_byte_timeout: float | None = DEFAULT_FIRST_BYTE_TIMEOUT_S,
        event_silence_timeout: float | None = None,
        pre_content_heartbeat_budget: float | None = DEFAULT_PRE_CONTENT_HEARTBEAT_BUDGET_S,
        http_client: httpx.AsyncClient | None = None,
        retry: RetryPolicy | None = None,
        routing_arm: str | None = None,
    ) -> None:
        self._api_key = api_key or os.environ.get("OPENAI_API_KEY", "")
        self._base_url = base_url
        # Read once: one client sends one arm for its whole life. The default
        # depends on the endpoint (see the module docstring).
        self._routing_arm = resolve_routing_arm(
            routing_arm if routing_arm is not None else os.environ.get(ROUTING_ARM_ENV),
            "B" if _is_codex_url(base_url) else "A",
        )
        self._routing_hint = (
            os.environ.get(ROUTING_HINT_ENV, "").strip().lower() in _TRUTHY
        )
        self._auth = auth
        self._timeout = timeout
        # Wall clock for one whole model call, above the per-read ``timeout``.
        # None disables it. See fluid.providers._transport.
        self._stream_deadline = stream_deadline
        # Wall clock from sending the request to its first SSE frame (headers
        # included; a heartbeat counts). Headers that never came are retried
        # on the transport budget; a 200 followed by silence is reported as a
        # truncated stream. None or 0 disables it. See
        # fluid.providers._transport.FirstByteTimeout.
        self._first_byte_timeout = first_byte_timeout
        # Wall clock from the headers to the first real (data) event. A
        # heartbeat keeps the read timeout and the first-byte timer satisfied,
        # so a server that answers 200 and then sends only heartbeats would
        # otherwise be bounded by the stream deadline alone (or nothing when
        # that is off). Once heartbeats have been the only frames for this
        # long, the stream ends as truncated. After the first data event the
        # bound no longer applies: with encrypted-only reasoning, heartbeats
        # can be the only frames for minutes, and only the stream deadline
        # caps that. None means the per-read ``timeout``; 0 disables it.
        self._event_silence_timeout = (
            timeout if event_silence_timeout is None else event_silence_timeout
        )
        # Wall clock from the headers during which a response that has sent
        # at most its own start and heartbeats (no reasoning item, no output) is
        # left alone. Past it the stream is closed and the request re-sent,
        # on the same retry budget as a retriable in-stream error. Any other
        # event (a reasoning item opening, output) ends the bound for that
        # attempt. Never applied to a native image generation, which must not
        # be replayed. None or 0 disables it.
        self._pre_content_heartbeat_budget = pre_content_heartbeat_budget
        self._http = http_client
        self._retry = retry or RetryPolicy()

    def estimate_cost(self, model: str, usage: dict) -> float | None:
        """Optional engine cost hook: list-price estimate for one model call."""
        return _estimate_cost(model, usage)

    def classify_error(self, error: dict) -> ErrorClass:
        """Retry class of an in-stream error; never drops the affinity key."""
        return _classify_error(error)

    def supports_input_audio(self, model: str) -> bool:
        # Only the subscription endpoint has been verified. Never infer this
        # from a model name shared by a proxy or a public API client.
        return (
            self._base_url == CODEX_RESPONSES_URL and self._auth is not None
            and model == CHATGPT_AUDIO_MODEL
        )

    def _is_codex_backend(self) -> bool:
        """True when this client is pointed at the ChatGPT/Codex responses URL.

        Codex-only headers (``chatgpt-account-id``, ``OpenAI-Beta``,
        ``originator``) must not leak to other Responses endpoints such as
        ``api.x.ai``.
        """
        return _is_codex_url(self._base_url)

    @property
    def routing_arm(self) -> str:
        """The routing arm this client sends (A-D), for the engine's probe."""
        return self._routing_arm

    def _routing_hint_headers(self, model: str | None, tier: object) -> dict[str, str]:
        """``x-codex-routing-hint`` when the hint is on (arms B-D, Codex only)."""
        if (
            not self._routing_hint
            or not model
            or self._routing_arm == "A"
            or not self._is_codex_backend()
        ):
            return {}
        hint = f"model={model}"
        if isinstance(tier, str) and tier:
            hint += f";tier={tier}"
        return {ROUTING_HINT_HEADER: hint}

    def routing_headers(self, request: ProviderRequest | None = None) -> dict[str, str]:
        """The headers that pick the backend route, without credentials.

        The engine's cache probe hashes these into the request identity: a
        cache lives on a route, so a header change can cost the cache even
        when the body is byte-identical. ``_headers`` sends all of these.
        Under arms B-D, ``request`` adds the session-stable identity headers
        (``session-id``, ``thread-id``) and, when ``FLUID_RESPONSES_ROUTING_HINT``
        is on, ``x-codex-routing-hint``. ``x-client-request-id`` repeats
        ``thread-id``, so hashing it adds nothing, and ``x-codex-turn-state``
        stays out because it changes on every turn by design: hashing it
        would read every turn start as a routing change.
        """
        headers: dict[str, str] = {}
        if self._auth is not None and self._is_codex_backend():
            account_id = getattr(self._auth, "account_id", None)
            if account_id:
                headers["chatgpt-account-id"] = account_id
            headers["OpenAI-Beta"] = "responses=experimental"
            headers["originator"] = "codex_cli_rs"
        if request is not None and self._routing_arm != "A" and self._is_codex_backend():
            headers.update(self._session_headers(request.extra, request.wire_state))
            headers.update(self._routing_hint_headers(
                request.model, request.extra.get("service_tier"),
            ))
        return headers

    async def _headers(
        self,
        body: dict | None = None,
        wire: WireState | None = None,
        request_id: str | None = None,
        model: str | None = None,
    ) -> dict[str, str]:
        headers = {
            "content-type": "application/json",
            "accept": "text/event-stream",
        }
        if self._auth is not None:
            token = await self._auth.get_access_token()
            headers["Authorization"] = f"Bearer {token}"
        else:
            headers["Authorization"] = f"Bearer {self._api_key}"
        # After the token: an auth that loads its account id lazily has it now.
        headers.update(self.routing_headers())
        if self._routing_arm != "A" and self._is_codex_backend():
            headers.update(self._identity_headers(body or {}, wire, request_id))
            # The same hint routing_headers(request) reports: the body's
            # service_tier is the request's extra passed through.
            headers.update(self._routing_hint_headers(
                model, (body or {}).get("service_tier"),
            ))
        return headers

    def _identity_headers(
        self, body: dict, wire: WireState | None, request_id: str | None
    ) -> dict[str, str]:
        """Codex routing identity for arms B-D (Codex backend only).

        ``session-id`` carries the cache key, as Codex sends it: "ChatGPT
        derives cache affinity from the Responses session-id header".
        """
        out = self._session_headers(body, wire)
        # Codex sends the thread id here, not a per-request id
        # (codex-api/src/endpoint/responses.rs). With no session identity at
        # all there is no thread id, and a fresh id stands in.
        out["x-client-request-id"] = out.get("thread-id") or request_id or uuid.uuid4().hex
        if self._routing_arm == "C" and wire is not None and wire.turn_state:
            out[TURN_STATE_HEADER] = wire.turn_state
        return out

    @staticmethod
    def _session_headers(body: dict, wire: WireState | None) -> dict[str, str]:
        """``session-id`` and ``thread-id``: the identity headers that stay
        the same for a whole session and role.

        ``body`` is the request body or the request's ``extra``; both carry
        the same ``prompt_cache_key``.
        """
        out: dict[str, str] = {}
        cache_key = body.get("prompt_cache_key")
        session = cache_key if isinstance(cache_key, str) and cache_key else None
        if session is None and wire is not None:
            session = wire.session_id
        if session is not None:
            out["session-id"] = session
            out["thread-id"] = wire.thread_id if wire is not None else session
        return out

    def _capture_turn_state(self, resp: httpx.Response, wire: WireState | None) -> None:
        """Arm C: keep the first turn-state token a turn's responses return."""
        if (
            self._routing_arm != "C"
            or wire is None
            or wire.turn_marker is None
            or wire.turn_state is not None
            or resp.status_code != 200
        ):
            return
        token = resp.headers.get(TURN_STATE_HEADER)
        if token:
            wire.turn_state = token

    def _log_quota_headers(self, resp: httpx.Response, model: str) -> None:
        """Debug-log the usage-limit headers of one response (experiment E1)."""
        if not log.isEnabledFor(logging.DEBUG):
            return
        quota = {
            key.lower(): value for key, value in resp.headers.items()
            if key.lower().startswith(_QUOTA_HEADER_PREFIXES)
            and key.lower() != TURN_STATE_HEADER
        }
        retry_after = resp.headers.get("retry-after")
        if retry_after:
            quota["retry-after"] = retry_after
        if quota:
            log.debug(
                "openai_responses usage-limit headers (arm=%s status=%s model=%s): %s",
                self._routing_arm, resp.status_code, model,
                json.dumps(quota, sort_keys=True),
            )

    async def _prewarm(self, request: ProviderRequest, wire: WireState) -> None:
        """Arm D's turn-start prewarm: a hook that logs and sends nothing.

        The only documented prewarm is ``response.create`` with
        ``generate: false`` in the Responses WebSocket mode, and it primes
        that connection. This client speaks HTTP SSE, where no equivalent is
        documented, and an unknown field could start a billed generation.
        """
        log.info(
            "openai_responses routing arm D: turn-start prewarm skipped, no "
            "HTTP equivalent of generate:false (session=%s role=%s turn=%s model=%s)",
            wire.session_id, wire.role, wire.turn_marker, request.model,
        )

    def stream(self, request: ProviderRequest) -> AsyncIterator[StreamChunk]:
        # Error chunks lose the request's own credential: an OAuth token is
        # added to ``secrets`` as each attempt fetches it.
        secrets = [self._api_key]
        return redact_errors(self._stream(request, secrets), secrets)

    async def _stream(
        self, request: ProviderRequest, secrets: list[str]
    ) -> AsyncIterator[StreamChunk]:
        # A resumed history (or an LRU eviction) can require image encoding.
        body = await asyncio.to_thread(
            build_request_body, request, input_audio=self.supports_input_audio(request.model),
        )
        if self._is_codex_backend():
            # The ChatGPT/Codex backend is not the public Responses API and
            # answers an output ceiling with HTTP 400 (the Codex CLI never
            # sends one). The model's own maximum applies instead.
            body.pop("max_output_tokens", None)
        # An uncertain media request can already have generated a billed image.
        # Keep an explicit auth-refresh retry, but never replay a native image
        # generation after a transport failure or an ambiguous server error.
        native_image = any(t.get("type") == "image_generation" for t in (body.get("tools") or ()) if isinstance(t, dict))
        transport_retries = 0 if native_image else self._retry.transport_retries
        # Routing identity (arms B-D; see the module docstring). The wire
        # state belongs to the calling loop and role; one-off callers pass
        # none and get no turn state.
        wire = request.wire_state
        request_id = uuid.uuid4().hex
        if wire is not None and self._routing_arm in ("C", "D") and self._is_codex_backend():
            new_turn = wire.begin(request.extra.get(TURN_MARKER_KEY))
            if new_turn and self._routing_arm == "D":
                await self._prewarm(request, wire)
        owned: httpx.AsyncClient | None = None
        attempt = 0
        refreshed_401 = False
        start_sent = False
        try:
            while True:
                yielded = False
                client, owned = self._pick_client(owned)
                diagnostics = StreamDiagnostics(
                    self.name, self._base_url, request.model, attempt + 1
                )
                try:
                    headers = await self._headers(body, wire, request_id, request.model)
                    secrets.extend(header_secrets(headers))
                    trace_request("openai_responses", body)
                    first_byte = self._first_byte_timeout
                    sent_at = time.monotonic()
                    async with contextlib.AsyncExitStack() as scope:
                        resp = await open_stream(
                            scope, client, "POST", self._base_url,
                            first_byte_timeout=first_byte, json=body, headers=headers,
                        )
                        diagnostics.received_headers(resp)
                        self._log_quota_headers(resp, request.model)
                        self._capture_turn_state(resp, wire)
                        if resp.status_code == 200:
                            normalizer = ResponsesStreamNormalizer()
                            # Heartbeats become provider_alive chunks: with
                            # encrypted-only reasoning they can be the only
                            # frames for minutes once response.created has
                            # arrived. Before the first data event they count
                            # for at most the heartbeat-only bound below;
                            # after it, the stream deadline alone caps the
                            # call.
                            # The headers took part of the first-byte budget;
                            # the first frame gets the rest (never less than a
                            # sliver, so a slow header does not fail the read).
                            first_frame_wait = (
                                max(first_byte - (time.monotonic() - sent_at), 0.05)
                                if first_byte and first_byte > 0 else None
                            )
                            events = with_deadline(
                                sse_events(diagnostics.lines(), keepalives=True),
                                self._stream_deadline,
                                first_item_timeout=first_frame_wait,
                                first_byte_budget=first_byte,
                            )
                            # message_start (sent on response.created) is held
                            # until the next chunk, and an in-stream error that
                            # arrives before any content is retried when it is
                            # retriable. Exactly one message_start reaches the
                            # engine across attempts: once one has been
                            # released, a retry's own start is dropped.
                            pending_start: StreamChunk | None = None
                            content = False
                            # Set once the response's own end (usage +
                            # message_stop) or an error reached the engine; a
                            # body that ends before either was cut off.
                            terminal = False
                            retry_class: ErrorClass | None = None
                            retry_budget = self._retry.max_retries
                            # Heartbeat-only bound: applies only until the
                            # first data event (proof of life for the first
                            # frame, not a limit on later reasoning).
                            silence_limit = self._event_silence_timeout
                            headers_at = time.monotonic()
                            frame_seen = False
                            data_seen = False
                            heartbeats_only = False
                            # Pre-content budget: the response exists but has
                            # sent nothing past its own start (#1992).
                            idle_budget = self._pre_content_heartbeat_budget
                            started_work = False
                            no_content_cut = False
                            while True:
                                # The same budget on a clock: a server that
                                # sends no heartbeats either gives the checks
                                # below nothing to run on. Until the first
                                # frame the first-byte timeout is the limit.
                                silence_left = (
                                    max(idle_budget - (time.monotonic() - headers_at), 0)
                                    if frame_seen and not started_work and not native_image
                                    and idle_budget and idle_budget > 0
                                    and attempt < retry_budget else None
                                )
                                try:
                                    async with asyncio.timeout(silence_left):
                                        event_name, data = await anext(events)
                                except StopAsyncIteration:
                                    break
                                except TimeoutError:
                                    if silence_left is None:
                                        raise
                                    no_content_cut = True
                                    break
                                frame_seen = True
                                if event_name != KEEPALIVE_EVENT:
                                    data_seen = True
                                    if event_name not in _PRE_CONTENT_IDLE_EVENTS:
                                        started_work = True
                                elif (
                                    not data_seen
                                    and silence_limit and silence_limit > 0
                                    and time.monotonic() - headers_at > silence_limit
                                ):
                                    heartbeats_only = True
                                    break
                                elif (
                                    not started_work and not native_image
                                    and idle_budget and idle_budget > 0
                                    and attempt < retry_budget
                                    and time.monotonic() - headers_at > idle_budget
                                ):
                                    no_content_cut = True
                                    break
                                for chunk in normalizer.consume(event_name, data):
                                    if chunk.kind == "message_start":
                                        # Held, so not yet yielded: a
                                        # transport failure before the first
                                        # content item is replayed, as on the
                                        # Anthropic lane.
                                        if not start_sent:
                                            pending_start = chunk
                                        continue
                                    if chunk.kind == "error" and not content and not native_image:
                                        verdict = self.classify_error(chunk.payload)
                                        budget = self._retry.max_retries
                                        if verdict.max_retries is not None:
                                            budget = min(budget, verdict.max_retries)
                                        # A "try again in Xs" past the long
                                        # floor is longer than this client
                                        # waits: retrying sooner only meets
                                        # the same refusal, so it surfaces.
                                        too_long = (
                                            verdict.retry_after is not None
                                            and verdict.retry_after > LONG_BACKOFF_FLOOR_S
                                        )
                                        if verdict.retriable and attempt < budget and not too_long:
                                            retry_class = verdict
                                            retry_budget = budget
                                            break
                                        if verdict.retriable and too_long:
                                            # Same shape as refusal_delay's
                                            # surfaced wait, for the host.
                                            chunk.payload["retry_after_seconds"] = verdict.retry_after
                                    if pending_start is not None:
                                        start_sent = True
                                        yield pending_start
                                        pending_start = None
                                    # A liveness signal is not delivered
                                    # content, so it leaves a pre-content
                                    # failure retriable.
                                    if chunk.kind != "provider_alive":
                                        yielded = True
                                        content = True
                                    if chunk.kind in ("message_stop", "error"):
                                        terminal = True
                                    yield chunk
                                if retry_class is not None:
                                    break
                            if retry_class is not None or no_content_cut:
                                await events.aclose()
                                elapsed = time.monotonic() - sent_at
                                if retry_class is not None:
                                    if retry_class.retry_after is not None:
                                        # The provider said when (never past
                                        # the long floor: longer surfaces).
                                        wait = retry_class.retry_after
                                    else:
                                        wait = max(
                                            self._retry.delay(attempt),
                                            retry_class.backoff_floor,
                                        )
                                    code = retry_class.code or "error"
                                    reason = (
                                        f"in-stream {code} before content "
                                        f"after {elapsed:.0f}s"
                                    )
                                    cause = "provider_error"
                                    log.warning(
                                        "Retrying openai_responses call after an "
                                        "in-stream error before content (code=%s, "
                                        "attempt %d of %d, %.0fs after the request "
                                        "was sent)", code, attempt + 1,
                                        retry_budget, elapsed,
                                    )
                                else:
                                    wait = self._retry.delay(attempt)
                                    reason = f"no content for {elapsed:.0f}s"
                                    cause = "no_content"
                                    log.warning(
                                        "Retrying openai_responses call: nothing "
                                        "but heartbeats for %.0fs before content "
                                        "(budget %gs, attempt %d of %d)",
                                        elapsed, idle_budget, attempt + 1,
                                        retry_budget,
                                    )
                                # The host learns the call is being re-sent
                                # (the engine turns this into ProviderRetry).
                                # A held start goes first, so acceptance still
                                # leads; the retry's own start is then dropped.
                                if pending_start is not None:
                                    start_sent = True
                                    yield pending_start
                                yield StreamChunk("provider_retry", {
                                    "attempt": attempt + 1,
                                    "max_attempts": retry_budget,
                                    "reason": reason,
                                    "delay_seconds": wait,
                                    "cause": cause,
                                    "elapsed_seconds": round(elapsed, 1),
                                })
                                await asyncio.sleep(wait)
                                attempt += 1
                                continue
                            if heartbeats_only:
                                await events.aclose()
                            if pending_start is not None:
                                start_sent = True
                                yield pending_start
                            if not terminal:
                                payload = truncated_stream_payload("response.completed")
                                if heartbeats_only:
                                    payload["message"] += (
                                        f" (only heartbeats for {silence_limit:g}s)"
                                    )
                                yield StreamChunk("error", payload)
                            return
                        text = (await resp.aread()).decode(errors="replace")
                        # One free retry: a 401 with the OAuth hook refreshes
                        # the rotated token (doesn't consume a backoff attempt).
                        if (
                            resp.status_code == 401
                            and self._auth is not None
                            and not refreshed_401
                        ):
                            # Name the token this send used: by the time a
                            # late 401 lands, another call may already have
                            # renewed it, and the hook must not rotate again.
                            await self._auth.on_401(
                                headers["Authorization"].removeprefix("Bearer "))
                            refreshed_401 = True
                            continue
                        refusal = refusal_payload(
                            resp.status_code, text, resp.headers.get("retry-after"),
                            secrets=secrets)
                        wait = None if native_image else self._retry.refusal_delay(
                            attempt, refusal, resp.headers.get("retry-after"))
                        if wait is not None:
                            yield StreamChunk("provider_retry", refusal_retry_payload(
                                attempt, self._retry.max_retries, resp.status_code, wait))
                            await asyncio.sleep(wait)
                            attempt += 1
                            continue
                        yield StreamChunk("error", refusal)
                        return
                except StreamDeadlineExceeded as exc:
                    yield StreamChunk("error", deadline_error_payload(exc))
                    return
                except RuntimeError as exc:
                    # httpx answers a send on a closed client with a plain
                    # RuntimeError. Nothing was sent, so this is a pre-stream
                    # failure: _pick_client already dropped the dead injected
                    # client, and the next attempt builds a live one.
                    if not is_closed_client_error(exc):
                        raise
                    self._http = None
                    if not yielded and attempt < transport_retries:
                        await asyncio.sleep(self._retry.delay(attempt))
                        attempt += 1
                        continue
                    yield StreamChunk(
                        "error",
                        {
                            "message": f"{type(exc).__name__}: {exc}",
                            "retriable": True,
                        },
                    )
                    return
                except httpx.TransportError as exc:
                    if isinstance(exc, FirstByteTimeout) and diagnostics.response is not None:
                        # A 200 and then silence: the call was accepted (and
                        # may be billed), so it is not re-sent here. Reported
                        # as the empty stream it is; the engine's
                        # empty-completion retry decides whether to re-send.
                        diagnostics.failure(exc, yielded=yielded, retrying=False)
                        payload = truncated_stream_payload("response.completed")
                        payload["message"] += first_byte_note(exc.budget)
                        yield StreamChunk("error", payload)
                        return
                    evidence = diagnostics.failure(
                        exc, yielded=yielded,
                        retrying=not yielded and attempt < transport_retries,
                    )
                    # Pre-stream connection failures retry; mid-stream ones
                    # don't (chunks were already delivered downstream).
                    if not yielded and attempt < transport_retries:
                        await asyncio.sleep(self._retry.delay(attempt))
                        attempt += 1
                        continue
                    yield StreamChunk(
                        "error",
                        {
                            "message": f"{type(exc).__name__}: {exc}",
                            "retriable": False,
                            "transport_failure": evidence,
                            # A native image generation may already have
                            # produced (and billed) an image, so the engine
                            # must not re-send it either.
                            "replay_safe": not native_image,
                        },
                    )
                    return
        finally:
            if owned is not None:
                await owned.aclose()

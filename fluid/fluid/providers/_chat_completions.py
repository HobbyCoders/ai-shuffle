"""Shared OpenAI-compatible chat/completions machinery.

Everything here is provider-neutral: message translation (normalized
``Message``s → chat/completions ``messages``), tool-spec translation, usage
normalization, the SSE-chunk → StreamChunk normalizer, and the streaming POST
loop with retry. Provider-specific request-body flavoring (OpenRouter's
``usage: {include}``, cache_control placement, ``reasoning``) stays in each
provider's ``serialize.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Iterable
from typing import Any

import httpx

from fluid.context.screening import redact_text
from fluid.providers._trace import trace_request

from fluid.messages import (
    Image,
    Message,
    Reasoning,
    Text,
    Thinking,
    ToolResultBlock,
    ToolUseBlock,
    UnknownBlock,
)
from fluid.providers._retry import (
    SYMBOLIC_CODE_STATUS,
    RetryPolicy,
    billing_error_code,
    coerce_status,
    is_retriable_status,
    usage_limit_evidence,
)
from fluid.providers._sse import sse_events
from fluid.providers._transport import (
    DEFAULT_FIRST_BYTE_TIMEOUT_S,
    DEFAULT_STREAM_DEADLINE_S,
    StreamDiagnostics,
    StreamDeadlineExceeded,
    deadline_error_payload,
    first_byte_note,
    header_secrets,
    is_closed_client_error,
    billing_summary,
    is_usable_client,
    open_stream,
    provider_error_summary,
    redact_errors,
    refusal_payload,
    refusal_retry_payload,
    usage_limit_summary,
)
from fluid.providers.base import StreamChunk, flatten_system
from fluid.tools.images import condition_image

log = logging.getLogger(__name__)

# ─── request: Message[] → chat/completions messages ──────────────────────────


def system_message(system: Any) -> dict[str, Any] | None:
    """Flatten fluid's ``system`` (str or block list) into one system message."""
    text = flatten_system(system)
    if text is None:
        return None
    return {"role": "system", "content": text}


def tool_result_text(block: ToolResultBlock) -> str:
    parts: list[str] = []
    for c in block.content:
        if isinstance(c, Text):
            parts.append(c.text)
        elif isinstance(c, Image):
            # Never dump block dicts — a full base64 payload as text is worse
            # than useless. Images ride the content array (see
            # tool_result_content) when the leg carries them at all.
            parts.append("[image attached]")
        elif isinstance(c, UnknownBlock):
            continue  # a block kind from a newer release renders nothing
        else:
            parts.append(json.dumps(c.to_dict(), separators=(",", ":"), ensure_ascii=False))
    return "".join(parts)


def tool_result_content(block: ToolResultBlock) -> str:
    """Content for a role:"tool" message — always a plain string.

    The OpenAI chat/completions schema defines tool content as text. Sending
    image_url parts inside a role:"tool" message is accepted by some proxies
    and forwarded upstream, where it makes providers answer HTTP 200 with an
    empty stream for the rest of the conversation. So each image leaves a
    marker in its position here and rides a following role:"user" message
    instead (see translate_message). Dumping the Image block as JSON is not an
    option either — that shipped hundreds of KB of base64 as TEXT on every
    subsequent request.
    """
    parts: list[str] = []
    for c in block.content:
        if isinstance(c, Text):
            parts.append(c.text)
        elif isinstance(c, Image):
            parts.append("[image attached — see the user message that follows]")
        elif isinstance(c, UnknownBlock):
            continue  # a block kind from a newer release renders nothing
        else:
            parts.append(json.dumps(c.to_dict(), separators=(",", ":"), ensure_ascii=False))
    return "".join(parts)


def image_part(block: Image) -> dict[str, Any]:
    if not block.data.strip():
        return {"type": "text", "text": "[image omitted: empty data]"}
    media_type, data = condition_image(block.media_type, block.data)
    return {
        "type": "image_url",
        "image_url": {"url": f"data:{media_type};base64,{data}"},
    }


def merge_user_runs(messages: list[Message]) -> list[Message]:
    """Fold each run of consecutive user messages into one, blocks in order.

    History can hold a tool-result node followed by a stored harness note
    (the plan reminder). Strict chat templates (Mistral-7B-Instruct and
    similar) refuse two user turns in a row. Only the newest message ever
    gains blocks, so a request stays a prefix of the next one.
    """
    out: list[Message] = []
    for msg in messages:
        if out and msg.role == "user" and out[-1].role == "user":
            prev = out[-1]
            out[-1] = Message(
                role="user", content=[*prev.content, *msg.content],
                provider_meta=prev.provider_meta,
            )
        else:
            out.append(msg)
    return out


def translate_message(msg: Message) -> list[dict[str, Any]]:
    """One fluid ``Message`` → one or more chat/completions messages.

    Tool results become standalone ``role:"tool"`` messages (emitted first, in
    order) whose content is always text; images carried by a tool result move
    into the single user message that follows them. Text/image blocks coalesce
    into that same one user/assistant message; an assistant's tool_use blocks
    attach as a ``tool_calls`` array. Reasoning and thinking blocks are dropped.
    """
    out: list[dict[str, Any]] = []
    text_parts: list[str] = []
    images: list[Image] = []
    tool_calls: list[dict[str, Any]] = []
    tool_result_images: list[tuple[str, list[Image]]] = []

    for block in msg.content:
        if isinstance(block, Text):
            text_parts.append(block.text)
        elif isinstance(block, Image):
            images.append(block)
        elif isinstance(block, ToolUseBlock):
            tool_calls.append(
                {
                    "id": block.id,
                    "type": "function",
                    "function": {
                        "name": block.name,
                        "arguments": json.dumps(
                            block.input, separators=(",", ":"), ensure_ascii=False
                        ),
                    },
                }
            )
        elif isinstance(block, ToolResultBlock):
            out.append(
                {
                    "role": "tool",
                    "tool_call_id": block.tool_use_id,
                    "content": tool_result_content(block),
                }
            )
            found = [c for c in block.content if isinstance(c, Image)]
            if found:
                tool_result_images.append((block.tool_use_id, found))
        elif isinstance(block, (Reasoning, Thinking)):
            continue  # no verbatim reasoning round-trip on chat/completions

    if msg.role == "assistant":
        message: dict[str, Any] = {"role": "assistant"}
        message["content"] = "".join(text_parts) if text_parts else None
        if tool_calls:
            message["tool_calls"] = tool_calls
        # Skip a wholly-empty assistant message (e.g. a reasoning-only turn).
        if message["content"] or tool_calls:
            out.append(message)
    else:
        # Images pulled out of tool results lead the user message that follows
        # them, each labelled with the tool call it answers.
        lead_parts: list[dict[str, Any]] = []
        for tool_use_id, tool_images in tool_result_images:
            lead_parts.append(
                {"type": "text", "text": f"Image from tool result {tool_use_id}:"}
            )
            lead_parts.extend(image_part(i) for i in tool_images)

        if lead_parts or images:
            content: list[dict[str, Any]] = list(lead_parts)
            if text_parts:
                content.append({"type": "text", "text": "".join(text_parts)})
            content.extend(image_part(i) for i in images)
            out.append({"role": msg.role, "content": content})
        elif text_parts:
            out.append({"role": msg.role, "content": "".join(text_parts)})
    return out


def translate_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fluid tool specs → OpenAI function specs."""
    return [
        {
            "type": "function",
            "function": {
                "name": tool.get("name"),
                "description": tool.get("description", ""),
                "parameters": tool.get(
                    "input_schema", {"type": "object", "properties": {}}
                ),
            },
        }
        for tool in tools
    ]


# ─── usage / stop-reason mapping ─────────────────────────────────────────────

_STOP_REASON = {
    "tool_calls": "tool_use",
    "stop": "end_turn",
    "length": "max_tokens",
    "content_filter": "end_turn",
    "function_call": "tool_use",
}


def map_stop_reason(finish_reason: str) -> str:
    return _STOP_REASON.get(finish_reason, "end_turn")


def normalize_usage(usage: dict[str, Any]) -> dict[str, int]:
    """prompt/completion/cached token counts, each degrading to 0."""
    prompt = int(usage.get("prompt_tokens", 0) or 0)
    completion = int(usage.get("completion_tokens", 0) or 0)
    cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0)
    cache_write = int(
        (usage.get("prompt_tokens_details") or {}).get("cache_write_tokens", 0) or 0
    )
    return {
        "input_tokens": max(prompt - cached - cache_write, 0),
        "output_tokens": completion,
        "cache_read_input_tokens": cached,
        "cache_creation_input_tokens": cache_write,
        "total_tokens": int(usage.get("total_tokens", 0) or 0),
    }


# ─── response: chat/completions SSE chunks → StreamChunks ────────────────────


class ChatCompletionsNormalizer:
    """Stateful normalizer: feed parsed chat/completions SSE chunks, get
    StreamChunks. One instance per stream."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        # The request's own credential values: an in-stream error is
        # redacted against them before its message is clipped.
        self._secrets = secrets
        self.errored = False
        self.finished = False
        # OpenRouter's own verdict on the upstream call, e.g. "network_error"
        # behind a normalized finish_reason of "stop". The engine surfaces it
        # when a completion comes back empty.
        self.native_stop_reason: str | None = None
        self._started = False
        self._index_of: dict[str, int] = {}  # logical key → fluid block index
        self._order: list[str] = []
        self._next_index = 0
        self._stop_reason = "end_turn"
        # A choice carried a finish_reason: the model said it was done.
        self._finish_seen = False
        self._content_filtered = False
        self._response_meta: dict[str, Any] = {}
        # Tool calls keyed without an ``index`` (some servers omit it): the
        # call id when the chunk carries one, else a fresh key per named call
        # with argument fragments attaching to the most recent call.
        self._last_tool_key: str | None = None
        self._anonymous_calls = 0

    def _tool_key(self, tc: dict[str, Any]) -> str:
        index = tc.get("index")
        if index is not None:
            return f"tool:{index}"
        call_id = tc.get("id")
        if call_id:
            self._last_tool_key = f"tool:id:{call_id}"
            return self._last_tool_key
        fn = tc.get("function") or {}
        if fn.get("name") or self._last_tool_key is None:
            self._anonymous_calls += 1
            self._last_tool_key = f"tool:anon:{self._anonymous_calls}"
        return self._last_tool_key

    def _open(self, key: str, block_type: str, **kw: Any) -> list[StreamChunk]:
        if key in self._index_of:
            return []
        index = self._next_index
        self._next_index += 1
        self._index_of[key] = index
        self._order.append(key)
        return [
            StreamChunk(
                "block_start",
                {
                    "index": index,
                    "block_type": block_type,
                    "tool_name": kw.get("tool_name"),
                    "tool_use_id": kw.get("tool_use_id"),
                    "block": kw.get("block", {}),
                },
            )
        ]

    def _consume_choices(
        self, choices: list[Any], *, failed: bool = False
    ) -> list[StreamChunk]:
        """Content deltas and finish state of one chunk's ``choices``. A
        chunk that reports a failure still delivers the deltas it carries,
        but its finish_reason ("error") does not finish the reply."""
        out: list[StreamChunk] = []
        for choice in choices:
            delta = choice.get("delta") or {}
            content = delta.get("content")
            if content:
                out += self._open("text", "text")
                out.append(
                    StreamChunk(
                        "text_delta", {"index": self._index_of["text"], "text": content}
                    )
                )
            reasoning = delta.get("reasoning")
            if reasoning:
                out += self._open("reasoning", "thinking")
                out.append(
                    StreamChunk(
                        "thinking_delta",
                        {"index": self._index_of["reasoning"], "text": reasoning},
                    )
                )
            for tc in delta.get("tool_calls") or []:
                key = self._tool_key(tc)
                fn = tc.get("function") or {}
                out += self._open(
                    key,
                    "tool_use",
                    tool_name=fn.get("name"),
                    tool_use_id=tc.get("id"),
                    block=tc,
                )
                args = fn.get("arguments")
                if args:
                    out.append(
                        StreamChunk(
                            "tool_args_delta",
                            {"index": self._index_of[key], "partial_json": args},
                        )
                    )
            if choice.get("finish_reason") and not failed:
                self._finish_seen = True
                self._stop_reason = map_stop_reason(choice["finish_reason"])
                if choice["finish_reason"] == "content_filter":
                    self._content_filtered = True
            if choice.get("native_finish_reason"):
                self.native_stop_reason = str(choice["native_finish_reason"])
        return out

    def _error_payload(self, err: Any) -> dict[str, Any]:
        """The ``error`` chunk for an in-stream error object (or none).

        The message is redacted before the summary and the clip are taken
        from it: a cut first could leave half a credential (a URL password
        without its ``@host``) that the stream's error wrapper no longer
        recognises."""
        if isinstance(err, dict):
            message = str(err.get("message") or err)
            code = err.get("code")
            if coerce_status(code) is None and err.get("status") is not None:
                code = err["status"]
        elif err:
            message, code = str(err), None
        else:
            message, code = "the provider ended the stream with an error", None
        message = redact_text(message, self._secrets)
        # The embedded code decides retriability, exactly as a non-200 status
        # would: a Cloudflare 520 from the upstream provider is a blip worth
        # another attempt, an auth or validation failure is not. A symbolic
        # code with an unambiguous HTTP twin ("server_error") reads as that
        # status; a billing code is a 402 whatever status came with it.
        status = coerce_status(code)
        if status is None and isinstance(code, str):
            status = SYMBOLIC_CODE_STATUS.get(code)
        summary = provider_error_summary(message)
        billing = billing_error_code(err)
        # A usage limit, and the typed verdict a host reads
        # (``ErrorEvent.usage_limit``): structured fields only, never the
        # wording or the wait.
        usage_limit = billing is None and usage_limit_evidence(
            status if status is not None else code, err)
        if billing is not None:
            status = 402
            summary = billing_summary(billing, summary)
        elif usage_limit:
            summary = usage_limit_summary(summary)
        return {
            # A symbolic code ("rate_limit_exceeded") is kept for logs;
            # ``status`` is only ever an HTTP status.
            "status": status,
            "code": code,
            "message": message[:2000],
            "provider_message": summary,
            # A usage limit keeps its 429 but is never retried.
            "retriable": is_retriable_status(status) and not usage_limit,
            **({"usage_limit": True} if usage_limit else {}),
        }

    def consume(self, name: str, data: dict[str, Any]) -> list[StreamChunk]:
        data = data or {}
        for source, target in (
            ("id", "generation_id"), ("model", "effective_model"),
            ("provider", "effective_provider"),
        ):
            if isinstance(data.get(source), str) and data[source]:
                self._response_meta[target] = data[source]
        out: list[StreamChunk] = []
        if not self._started:
            self._started = True
            out.append(StreamChunk("message_start", {"usage": {}, "message": {}}))

        # OpenRouter (and some proxies) answer upstream failures and rate
        # limits with HTTP 200 and a chunk carrying ``{"error": ...}``. Before
        # any content it comes alone; a failure after streaming began comes as
        # OpenRouter documents it, next to ``choices`` whose finish_reason is
        # "error". Either way the reply is not finished: without this the
        # turn would end as a normal answer holding the cut-off text.
        err = data.get("error")
        choices = data.get("choices") or []
        failed = bool(err) or any(
            isinstance(c, dict) and c.get("finish_reason") == "error" for c in choices
        )
        out += self._consume_choices(choices, failed=failed)
        if failed:
            self.errored = True
            error = self._error_payload(err)
            if self._response_meta.get("effective_model"):
                # Labels the cut-off reply with the model that wrote it.
                error["reply_model"] = self._response_meta["effective_model"]
            out.append(StreamChunk("error", error))
            return out

        # The terminal chunk (include_usage) carries usage with empty choices —
        # close every open block, then emit usage + message_stop.
        usage = data.get("usage")
        if usage is not None:
            if self._content_filtered and not self._order:
                out.append(self._filtered_before_output())
                return out
            if self._content_filtered and not self.native_stop_reason:
                self.native_stop_reason = "content_filter"
            for key in self._order:
                out.append(StreamChunk("block_stop", {"index": self._index_of[key]}))
            normalized: dict[str, Any] = dict(normalize_usage(usage))
            if self._response_meta:
                normalized["provider_response"] = dict(self._response_meta)
            cost = usage.get("cost")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                # Provider-reported cost (USD credits) wins over any estimate.
                normalized["cost_usd"] = float(cost)
            terminal: dict[str, Any] = {}
            if self.native_stop_reason:
                terminal["native_stop_reason"] = self.native_stop_reason
            served: dict[str, Any] = {}
            if self._response_meta.get("effective_model"):
                # The model the server says answered (the engine compares it
                # with the requested one; see fluid.engine.guardrail).
                served["served_model"] = self._response_meta["effective_model"]
            out.append(
                StreamChunk(
                    "usage",
                    {
                        "usage": normalized,
                        "stop_reason": self._stop_reason,
                        **terminal,
                        **served,
                    },
                )
            )
            out.append(StreamChunk("message_stop", dict(terminal)))
            self.finished = True
        return out

    def _filtered_before_output(self) -> StreamChunk:
        """The error for a content filter that fired before any output.

        A reply with nothing in it would render blank and say nothing about
        why; an error names the cause, and its ``content_filter`` verdict is
        what the engine reads as a provider safety check declining the call
        (fluid.engine.native ``_is_guardrail_block``).
        """
        self.errored = True
        return StreamChunk(
            "error",
            {
                "message": (
                    "the provider's content filter stopped the "
                    "response before any output"
                ),
                "retriable": False,
                "native_stop_reason": "content_filter",
            },
        )

    def finish_without_usage(self) -> list[StreamChunk]:
        """Terminal chunks for a stream that ended on ``[DONE]`` after a
        ``finish_reason`` but never sent the ``include_usage`` chunk.

        Servers that ignore ``stream_options`` (some local and self-hosted
        OpenAI-compatible builds) end every reply this way. The reply is
        complete, the usage is just unknown, so it closes like any other
        response with an empty usage object. Empty when the stream is not in
        that state; also empty when the provider gave its own upstream verdict
        (``native_finish_reason``) other than a content filter, which keeps the
        truncated-stream error.

        A content filter ends the same way it does with a usage chunk: before
        any output it is the filter error (the safety-check path), after some
        it closes the reply with its ``content_filter`` verdict.
        """
        if self.finished or self.errored or not self._finish_seen:
            return []
        if self._content_filtered:
            if not self._order:
                return [self._filtered_before_output()]
            if not self.native_stop_reason:
                self.native_stop_reason = "content_filter"
        elif self.native_stop_reason is not None:
            return []
        out = [
            StreamChunk("block_stop", {"index": self._index_of[key]})
            for key in self._order
        ]
        usage: dict[str, Any] = {}
        if self._response_meta:
            usage["provider_response"] = dict(self._response_meta)
        terminal: dict[str, Any] = {}
        if self.native_stop_reason:
            terminal["native_stop_reason"] = self.native_stop_reason
        answered: dict[str, Any] = {}
        if self._response_meta.get("effective_model"):
            # Labels the stored reply; the guardrail's served_model check
            # stays on the usage path it has always used.
            answered["reply_model"] = self._response_meta["effective_model"]
        out.append(StreamChunk(
            "usage",
            {"usage": usage, "stop_reason": self._stop_reason, **terminal, **answered},
        ))
        out.append(StreamChunk("message_stop", dict(terminal)))
        self.finished = True
        return out


# ─── streaming POST loop (shared by OpenRouter + local clients) ──────────────


# A dead upstream replica can answer 200 and then emit nothing but SSE keepalive
# comments (": OPENROUTER PROCESSING") indefinitely. Deadline the FIRST data
# event so the engine's empty-completion retry gets a chance to route around it
# instead of the caller staring at dead air. It applies after the headers
# whatever ``first_byte_timeout`` says; the first-byte budget (headers plus the
# first data event) can only shorten that wait, never lengthen it.
FIRST_DATA_TIMEOUT = 30.0


def stream_chat_completions(
    url: str,
    body: dict[str, Any],
    headers: dict[str, str],
    *,
    placeholder_key: str | None = None,
    **kwargs: Any,
) -> AsyncIterator[StreamChunk]:
    """POST ``body`` to ``url`` and normalize the SSE response into StreamChunks
    (see :func:`_stream_chat_completions`). Error chunks never carry the
    credential values in ``headers``, which a proxy can echo back, except
    ``placeholder_key``: a key the caller substituted because none was
    configured (see header_secrets).
    """
    secrets = header_secrets(headers, placeholder_key)
    return redact_errors(
        _stream_chat_completions(url, body, headers, secrets=secrets, **kwargs), secrets,
    )


async def _stream_chat_completions(
    url: str,
    body: dict[str, Any],
    headers: dict[str, str],
    *,
    secrets: list[str],
    http_client: httpx.AsyncClient | None,
    timeout: float,
    retry: RetryPolicy,
    track_provider_requests: bool = False,
    stream_deadline: float | None = DEFAULT_STREAM_DEADLINE_S,
    first_byte_timeout: float | None = DEFAULT_FIRST_BYTE_TIMEOUT_S,
) -> AsyncIterator[StreamChunk]:
    """POST ``body`` to ``url`` and normalize the SSE response into StreamChunks.

    Retries retriable statuses and pre-stream transport failures per ``retry``;
    mid-stream failures surface as an ``error`` chunk (chunks were already
    delivered downstream). When ``http_client`` is None — or the injected one
    has been closed by its owner — a client is created and closed per call.
    ``stream_deadline`` bounds one whole call in wall-clock seconds, above the
    per-read ``timeout``; None disables it.

    ``first_byte_timeout`` bounds the wait for the response headers plus the
    first data event (None or 0 disables it), as on the Anthropic client:
    headers that never arrive raise ``FirstByteTimeout``, a pre-content
    transport failure retried on ``retry.transport_retries``; a 200 followed
    by silence is reported as a truncated stream (the engine's empty-completion
    retry decides whether to re-send).
    """
    injected = http_client
    owned: httpx.AsyncClient | None = None

    def pick_client() -> httpx.AsyncClient:
        nonlocal injected, owned
        if is_usable_client(injected):
            assert injected is not None
            return injected
        if injected is not None:
            log.warning(
                "injected http client is closed; falling back to a per-call client"
            )
            injected = None
        if not is_usable_client(owned):
            owned = httpx.AsyncClient(timeout=timeout)
        assert owned is not None
        return owned

    attempt = 0
    logical_call_id = f"fluid-{uuid.uuid4().hex}"
    request_headers = dict(headers)
    if track_provider_requests:
        # Correlation only: OpenRouter does not document this as an idempotency key.
        request_headers["X-Fluid-Call-ID"] = logical_call_id
    attempts: list[dict[str, Any]] = []

    def with_request_evidence(payload: dict[str, Any]) -> dict[str, Any]:
        if track_provider_requests:
            payload["provider_requests"] = {
                "logical_call_id": logical_call_id,
                "attempts": list(attempts),
            }
        return payload
    try:
        while True:
            yielded = False
            client = pick_client()
            diagnostics = StreamDiagnostics(
                "chat_completions", url, str(body.get("model", "")), attempt + 1
            )
            call_deadline = (
                time.monotonic() + stream_deadline
                if stream_deadline and stream_deadline > 0
                else None
            )
            try:
                trace_request("chat_completions", body)
                sent_at = time.monotonic()
                async with contextlib.AsyncExitStack() as scope:
                    resp = await open_stream(
                        scope, client, "POST", url,
                        first_byte_timeout=first_byte_timeout,
                        json=body, headers=request_headers,
                    )
                    diagnostics.received_headers(resp)
                    attempt_meta = {
                        "attempt": attempt + 1,
                        "status": resp.status_code,
                    }
                    for header, field in (
                        ("x-generation-id", "generation_id"),
                        ("x-request-id", "request_id"),
                    ):
                        value = resp.headers.get(header)
                        if value:
                            attempt_meta[field] = value
                    attempts.append(attempt_meta)
                    # Surface the physical provider request as soon as its
                    # response headers arrive.  A stream may be interrupted
                    # before OpenRouter emits its terminal usage chunk; this
                    # early correlation record keeps that billable request
                    # visible to the engine even in that case.  Do not set the
                    # local ``yielded`` flag here: it deliberately means
                    # provider *content* was delivered and controls whether a
                    # pre-content transport failure may be retried.
                    if track_provider_requests:
                        yield StreamChunk(
                            "provider_request",
                            with_request_evidence({}),
                        )
                    if resp.status_code != 200:
                        text = (await resp.aread()).decode(errors="replace")
                        refusal = refusal_payload(
                            resp.status_code, text, resp.headers.get("retry-after"),
                            secrets=secrets)
                        wait = retry.refusal_delay(
                            attempt, refusal, resp.headers.get("retry-after"))
                        if wait is not None:
                            yield StreamChunk("provider_retry", refusal_retry_payload(
                                attempt, retry.max_retries, resp.status_code, wait))
                            await asyncio.sleep(wait)
                            attempt += 1
                            continue
                        yield StreamChunk("error", with_request_evidence(refusal))
                        return
                    normalizer = ChatCompletionsNormalizer(secrets)
                    # ``[DONE]`` is the server's own end-of-stream sentinel.
                    # sse_events drops it (it is not JSON), so it is noted on
                    # the way through: a stream that reached it was not cut.
                    # Reading stops there. A server that leaves the connection
                    # open after it (keepalives, a proxy holding the socket)
                    # would otherwise turn a finished reply into a timeout;
                    # leaving the response scope closes the connection.
                    done_seen = [False]

                    async def _lines(
                        source: AsyncGenerator[str, None] = diagnostics.lines(),
                        seen: list[bool] = done_seen,
                    ) -> AsyncIterator[str]:
                        try:
                            async for line in source:
                                if line.strip().replace(" ", "") == "data:[DONE]":
                                    seen[0] = True
                                    # A blank line flushes a frame the server
                                    # sent without its own terminator.
                                    yield ""
                                    return
                                yield line
                        finally:
                            await source.aclose()

                    events = sse_events(_lines()).__aiter__()
                    starved = False
                    awaiting_first = True
                    # The first-data wait: the fixed watchdog, cut to what the
                    # headers left of the first-byte budget (never less than
                    # a sliver, so a slow header does not fail the read).
                    first_data_wait = FIRST_DATA_TIMEOUT
                    first_byte_bound = False
                    if first_byte_timeout and first_byte_timeout > 0:
                        left = max(
                            first_byte_timeout - (time.monotonic() - sent_at), 0.05
                        )
                        if left < first_data_wait:
                            first_data_wait = left
                            first_byte_bound = True
                    # message_start is held until the first chunk after it,
                    # so an error the provider sends in place of content can
                    # be retried without the engine having seen a message
                    # begin. ``content_seen`` is that first chunk.
                    pending_start: StreamChunk | None = None
                    content_seen = False
                    retry_error: StreamChunk | None = None
                    overran = False
                    while True:
                        # Two clocks. The first-data watchdog catches a replica
                        # that answers 200 and says nothing; the call deadline
                        # catches the opposite failure — a stream that keeps
                        # talking forever, which resets every per-read timeout
                        # it touches. sse_events drops comment lines, so a
                        # keepalive heartbeat satisfies neither.
                        budget: float | None = (
                            first_data_wait if awaiting_first else None
                        )
                        # Which clock owns the budget decides how a timeout is
                        # reported. Comparing the wall clock afterwards is not
                        # reliable: asyncio timers can fire a tick early.
                        deadline_bound = False
                        if call_deadline is not None:
                            remaining = call_deadline - time.monotonic()
                            if remaining <= 0:
                                overran = True
                                break
                            if budget is None or remaining < budget:
                                budget = remaining
                                deadline_bound = True
                        try:
                            if budget is None:
                                event_name, data = await events.__anext__()
                            else:
                                event_name, data = await asyncio.wait_for(
                                    events.__anext__(), budget
                                )
                        except StopAsyncIteration:
                            break
                        except (asyncio.TimeoutError, TimeoutError):
                            if deadline_bound:
                                overran = True
                            else:
                                starved = True
                            break
                        awaiting_first = False
                        for chunk in normalizer.consume(event_name, data):
                            if chunk.kind == "message_start" and not content_seen:
                                pending_start = chunk
                                continue
                            if (
                                chunk.kind == "error"
                                and not content_seen
                                and chunk.payload.get("retriable")
                                and attempt < retry.max_retries
                            ):
                                # Refused before any content: the same
                                # verdict a non-200 status carries, so the
                                # same backoff applies.
                                retry_error = chunk
                                break
                            if pending_start is not None:
                                yielded = True
                                yield pending_start
                                pending_start = None
                            content_seen = True
                            if chunk.kind == "usage" and track_provider_requests:
                                payload = dict(chunk.payload)
                                usage = dict(payload.get("usage") or {})
                                usage["provider_requests"] = {
                                    "logical_call_id": logical_call_id,
                                    "attempts": list(attempts),
                                }
                                payload["usage"] = usage
                                chunk = StreamChunk("usage", payload)
                            yielded = True
                            yield chunk
                        if retry_error is not None:
                            break
                    if retry_error is not None:
                        await asyncio.sleep(retry.delay(attempt))
                        attempt += 1
                        continue
                    if done_seen[0] and not starved and not overran:
                        closing = normalizer.finish_without_usage()
                        if closing and pending_start is not None:
                            yielded = True
                            yield pending_start
                            pending_start = None
                        for chunk in closing:
                            if chunk.kind == "usage" and track_provider_requests:
                                payload = dict(chunk.payload)
                                payload["usage"] = {
                                    **payload["usage"],
                                    "provider_requests": {
                                        "logical_call_id": logical_call_id,
                                        "attempts": list(attempts),
                                    },
                                }
                                chunk = StreamChunk("usage", payload)
                            yielded = True
                            yield chunk
                    if pending_start is not None:
                        yielded = True
                        yield pending_start
                        pending_start = None
                    if overran:
                        yield StreamChunk(
                            "error",
                            with_request_evidence(
                                deadline_error_payload(
                                    StreamDeadlineExceeded(float(stream_deadline or 0))
                                )
                            ),
                        )
                        return
                    if starved or (not normalizer.finished and not normalizer.errored):
                        # Stream closed before the usage/terminal chunk, or the
                        # watchdog gave up waiting for its first byte of data:
                        # the provider dropped the connection, sent nothing, or
                        # is hanging. This is the shape that carries
                        # native_finish_reason without ever reaching
                        # usage/message_stop, so the upstream verdict rides the
                        # error chunk instead.
                        message = (
                            "stream ended before the provider sent "
                            "a terminal usage chunk (empty or truncated response)"
                        )
                        if starved and first_byte_bound:
                            message += first_byte_note(float(first_byte_timeout or 0))
                        elif starved:
                            message += f" (no data within {FIRST_DATA_TIMEOUT:g}s)"
                        truncated: dict[str, Any] = {
                            "message": message,
                            "retriable": False,
                        }
                        if normalizer.native_stop_reason:
                            truncated["native_stop_reason"] = (
                                normalizer.native_stop_reason
                            )
                        yield StreamChunk("error", truncated)
                    return
            except RuntimeError as exc:
                # httpx answers a send on a closed client with a plain
                # RuntimeError, which no transport handler sees. Nothing left
                # the process, so the next attempt gets a live client.
                if not is_closed_client_error(exc):
                    raise
                injected = None
                if not yielded and attempt < retry.transport_retries:
                    await asyncio.sleep(retry.delay(attempt))
                    attempt += 1
                    continue
                yield StreamChunk(
                    "error",
                    with_request_evidence({
                        "message": f"{type(exc).__name__}: {exc}",
                        "retriable": True,
                    }),
                )
                return
            except httpx.TransportError as exc:
                evidence = diagnostics.failure(
                    exc, yielded=yielded,
                    retrying=not yielded and attempt < retry.transport_retries,
                )
                # Pre-stream connection failures retry; mid-stream ones
                # don't (chunks were already delivered downstream).
                if attempts and attempts[-1].get("attempt") == attempt + 1:
                    attempts[-1]["transport_error"] = type(exc).__name__
                else:
                    attempts.append({
                        "attempt": attempt + 1,
                        "transport_error": type(exc).__name__,
                    })
                if not yielded and attempt < retry.transport_retries:
                    await asyncio.sleep(retry.delay(attempt))
                    attempt += 1
                    continue
                yield StreamChunk(
                    "error",
                    with_request_evidence({
                        "message": f"{type(exc).__name__}: {exc}",
                        "retriable": False,
                        "transport_failure": evidence,
                    }),
                )
                return
    finally:
        if owned is not None:
            await owned.aclose()

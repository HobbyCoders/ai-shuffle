"""Shared retry policy for the native provider clients.

Retries happen inside each client's ``stream``, and only when it is safe:
a non-200 on a retriable status, or a transport failure BEFORE any chunk has
been yielded. Once streaming has started, a failure is surfaced instead of
retried — the engine has already seen (and emitted) part of the message.
"""

from __future__ import annotations

import json
import math
import random
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

# HTTP statuses worth an automatic retry (rate limit / transient upstream).
# 504 is a gateway timeout (and Anthropic's ``timeout_error``), the same blip
# as Cloudflare's 524. 520-524 are Cloudflare's edge codes: an origin that
# misbehaved, refused the edge, or timed out. Providers fronted by Cloudflare
# (Z.AI among them) return them for blips that clear on the next attempt.
RETRIABLE_STATUSES = frozenset((408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 529))

# A refusal about money, not load: the account is out of credit or over a hard
# spend limit. OpenAI sends ``insufficient_quota`` with HTTP 429, the status of
# a rate limit, but no wait clears it, so it is never retried and is reported
# as 402 (Payment Required). A host then does not tell the user to wait for a
# usage window to reset.
BILLING_STATUS = 402
BILLING_ERROR_CODES = frozenset((
    "insufficient_quota",          # OpenAI, with HTTP 429
    "billing_hard_limit_reached",  # OpenAI
    "billing_not_active",          # OpenAI
    "insufficient_credits",        # symbolic spelling; OpenRouter sends ``code: 402``
    "billing_error",               # Anthropic error type
))

# A usage limit, not a rate limit: a subscription's or plan's allowance is
# spent (Codex's ``usage_limit_reached``, a Gemini per-day quota). It arrives
# as HTTP 429 like a per-minute rate limit, but no backoff clears it, so it is
# never retried: the turn stops and the user sees the limit. Only structured
# fields tell it apart (:func:`usage_limit_evidence`); any other 429 follows
# the retry policy, its Retry-After honoured.
USAGE_LIMIT_ERROR_CODES = frozenset((
    "usage_limit_reached",  # ChatGPT/Codex backend
    "usage_not_included",   # ChatGPT/Codex: the plan has no allowance at all
))
_USAGE_LIMIT_TEXT = re.compile(
    r"usage[ _-]limit"
    r"|session limit"
    r"|weekly limit"
    r"|(?:5|five)[ -]hour limit"
    # "You've hit your limit", "... your session limit", never "your rate
    # limit" or "your request limit for this minute" (a per-minute blip).
    r"|hit your (?!(?:rate|request|requests|token|tokens)[ -])(?:[a-z0-9-]+ )?limit"
    r"|limit reached\s*\|\s*\d{9,13}",
    re.IGNORECASE,
)


def _error_objects(body: object) -> list[dict]:
    if isinstance(body, (str, bytes)):
        text = body.decode(errors="replace") if isinstance(body, bytes) else body
        if "{" not in text:
            return []
        try:
            body = json.loads(text.strip())
        except ValueError:
            return []
    if not isinstance(body, dict):
        return []
    out = [body]
    if isinstance(body.get("error"), dict):
        out.insert(0, body["error"])
    return out


def is_usage_limit_text(text: object) -> bool:
    """True when an error's own words say a usage allowance is spent."""
    if isinstance(text, bytes):
        text = text.decode(errors="replace")
    return isinstance(text, str) and bool(_USAGE_LIMIT_TEXT.search(text))


# The result lines the Claude Code CLI itself writes at a plan limit: "You've
# hit your session limit · resets 11:10pm (America/New_York)", the weekly,
# 5-hour and model variants, and the older "Claude AI usage limit
# reached|<reset epoch>". Each names a reset; a provider's generic "usage
# limit on requests per minute" names none and is a rate limit.
_CLI_USAGE_LIMIT = re.compile(
    r"\b(?:session|weekly|(?:5|five)[ -]hour) limit\b[^\n]*?\bresets?\b"
    r"|hit your (?!(?:rate|request|requests|token|tokens)[ -])(?:[a-z0-9-]+ )?limit\b[^\n]*?\bresets?\b"
    r"|usage limit reached\s*\|\s*\d{9,13}",
    re.IGNORECASE,
)


def is_cli_usage_limit_text(text: object) -> bool:
    """True when ``text`` is one of the Claude Code CLI's plan-limit lines."""
    if isinstance(text, bytes):
        text = text.decode(errors="replace")
    return isinstance(text, str) and bool(_CLI_USAGE_LIMIT.search(text))


# A google.rpc quota violation naming a per-day quota ("quotaId":
# "GenerateRequestsPerDayPerProjectPerModel-FreeTier"): structured evidence
# that a daily allowance is spent, unlike a per-minute RESOURCE_EXHAUSTED.
_PER_DAY_QUOTA = re.compile(r"per[_ -]?day", re.IGNORECASE)


def _per_day_quota(obj: dict) -> bool:
    details = obj.get("details")
    if not isinstance(details, list):
        return False
    for detail in details:
        if not isinstance(detail, dict):
            continue
        fields: list[object] = []
        for violation in detail.get("violations") or ():
            if isinstance(violation, dict):
                fields += [violation.get("quotaId"), violation.get("quotaMetric")]
        metadata = detail.get("metadata")
        if isinstance(metadata, dict):
            fields += [metadata.get("quota_limit"), metadata.get("quota_limit_id")]
        if any(isinstance(f, str) and _PER_DAY_QUOTA.search(f) for f in fields):
            return True
    return False


def usage_limit_evidence(status: object, body: object = None) -> bool:
    """True when a refusal's STRUCTURED fields say an allowance is spent.

    Decides both whether the client resends the request (never, for a usage
    limit) and the typed verdict a host acts on (``ErrorEvent.usage_limit``:
    the usage banner, the resume after the reset, no Task re-dispatch). Only an error
    code naming a usage limit (:data:`USAGE_LIMIT_ERROR_CODES`) or a per-day
    quota violation in ``error.details`` counts. The provider's wording and
    the length of the wait it asks for never do: a "usage limit on requests
    per minute" or a 15-minute Retry-After is still a rate limit, whose wait
    the host keeps as a deadline.
    """
    code = coerce_status(status)
    if code is not None and code != 429:
        return False
    if isinstance(status, str) and status in USAGE_LIMIT_ERROR_CODES:
        return True
    for obj in _error_objects(body):
        for key in ("code", "type"):
            value = obj.get(key)
            if isinstance(value, str) and value in USAGE_LIMIT_ERROR_CODES:
                return True
        if _per_day_quota(obj):
            return True
    return False


# Symbolic in-stream error codes whose HTTP twin is unambiguous (OpenRouter
# and OpenAI-compatible servers spell some codes as names, not numbers).
SYMBOLIC_CODE_STATUS = {
    "rate_limit_exceeded": 429,
    "server_error": 500,
    "server_is_overloaded": 503,
    **dict.fromkeys(BILLING_ERROR_CODES, BILLING_STATUS),
}


def billing_error_code(body: object) -> str | None:
    """The billing code in a provider error body or error object, else None.

    ``body`` is a response body (text or parsed JSON) or an error object; the
    code may sit in ``error.code``, ``error.type`` or at the top level.
    """
    if isinstance(body, (str, bytes)):
        text = body.decode(errors="replace") if isinstance(body, bytes) else body
        if "{" not in text:
            return None
        try:
            body = json.loads(text.strip())
        except ValueError:
            return None
    if not isinstance(body, dict):
        return None
    candidates = [body]
    if isinstance(body.get("error"), dict):
        candidates.insert(0, body["error"])
    for obj in candidates:
        for key in ("code", "type"):
            value = obj.get(key)
            if isinstance(value, str) and value in BILLING_ERROR_CODES:
                return value
    return None


def coerce_status(value: object) -> int | None:
    """Best-effort HTTP status out of a provider-supplied code.

    Providers spell the code as an int, a numeric string, or a symbolic name
    ("rate_limit_exceeded"); only the first two carry a status.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def is_retriable_status(value: object) -> bool:
    """True when a provider-supplied status/code is worth another attempt.

    Anything unrecognized — a missing code, a symbolic one, an auth or
    validation failure — is treated as fatal, so a bad request never loops.
    """
    status = coerce_status(value)
    return status is not None and status in RETRIABLE_STATUSES


def parse_retry_after(value: str | None) -> float | None:
    """Seconds to wait per a ``Retry-After`` header, or None when unparseable.

    The header carries either a delay in seconds or an HTTP-date; both forms
    are in the wild. A date in the past means "now".
    """
    if not value:
        return None
    text = value.strip()
    try:
        return max(float(text), 0.0)
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max((when - datetime.now(timezone.utc)).total_seconds(), 0.0)


@dataclass(frozen=True, kw_only=True)
class RetryPolicy:
    max_retries: int = 3
    base_delay: float = 1.0  # seconds; doubles per attempt
    max_delay: float = 30.0
    # Retries after a transport failure (connect reset, read timeout) before
    # any byte of the response arrived. None means the same budget as
    # ``max_retries``. A metered provider that may have started a generation
    # sets this to 0: a status code says the request was refused, a dropped
    # socket does not.
    max_transport_retries: int | None = None
    # Fraction of the computed delay added at random, so clients that were
    # refused together do not come back together.
    jitter: float = 0.25

    @property
    def transport_retries(self) -> int:
        if self.max_transport_retries is None:
            return self.max_retries
        return self.max_transport_retries

    def delay(self, attempt: int, retry_after: str | None = None) -> float:
        """Backoff for the given 0-based attempt. A parseable Retry-After
        header is a minimum: the delay is never shorter than the server
        asked for (callers check :meth:`refusal_delay` first, which refuses
        to wait longer than ``max_delay``)."""
        delay = min(self.base_delay * (2 ** attempt), self.max_delay)
        wait = parse_retry_after(retry_after)
        if wait is not None:
            delay = max(delay, wait)
        if self.jitter > 0 and delay > 0:
            delay += random.uniform(0.0, delay * self.jitter)
        return delay

    def refusal_delay(
        self, attempt: int, refusal: dict, retry_after: str | None = None,
    ) -> float | None:
        """Seconds to wait before re-sending a refused request, or None to
        surface ``refusal`` now.

        None when the refusal is not retriable, the attempts are spent, or
        the server's Retry-After asks for longer than ``max_delay``: sending
        again before the server's time only meets the same refusal, so the
        error goes to the caller instead, with the wait it asked for
        (``retry_after_seconds``, and a note in ``message``).
        """
        if not refusal.get("retriable"):
            return None
        wait = parse_retry_after(retry_after)
        if wait is not None and wait > self.max_delay:
            refusal["retry_after_seconds"] = wait
            refusal["message"] = (
                f"the provider asked for {math.ceil(wait)}s before a retry, longer than "
                f"the {self.max_delay:g}s this client waits, so it was not "
                f"retried. {refusal.get('message', '')}"
            )
            return None
        if attempt >= self.max_retries:
            # The retries are spent, but the server still named its wait:
            # it rides along so the failure says when to try again.
            if wait is not None and wait > 0:
                refusal["retry_after_seconds"] = wait
            return None
        return self.delay(attempt, retry_after)

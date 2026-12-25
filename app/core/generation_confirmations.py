"""Approval for a generation above the price threshold.

In the app the owner decides on the regular permission prompt (:func:`ask_on_prompt`).
Elsewhere the tool hands the agent a one-use receipt, which survives the next
turn's tool-server rebuild.
"""
import asyncio
import json
import re
import secrets
import time
import uuid
from decimal import Decimal

from app.db.async_database import run_sync
from app.db.base import get_db
from fluid.tools.mcp.bundled_server import client_gone, ends_with_client

PREFIX = "network_generation_confirmation:"
SPEND_TOOL = "ApproveGenerationSpend"
TTL = 15 * 60


def _expired(value, now):
    try:
        return not float(json.loads(value)["expires"]) > now
    except (ValueError, TypeError, KeyError):
        return True


def spend_request(kind, candidate, prompt) -> dict:
    """The request the owner approves, which also identifies its retry (#523).
    The least a run costs is part of it; what one usually costs is only shown
    (``unpriced_question``), as a failed look-up of it changes nothing."""
    from app.core.generation_resolver import canonical_price

    price = canonical_price(candidate.price or {})
    request = {"kind": kind, "prompt": prompt, "model": candidate.model, "account": candidate.account,
               "worker": candidate.worker, "options": candidate.options,
               "price": str(price.get("total") or price.get("amount") or "?")}
    if candidate.priced_by:  # "fal-ai" names whichever account the key is for now
        request["fal_account"] = candidate.priced_by
    if candidate.notice:
        request["note"] = candidate.notice
    rate = price.get("rate") if price.get("total") is None else None
    if isinstance(rate, dict):
        # An unpriced run (generation_resolver.INTERACTIVE_UNPRICED_APPROVAL).
        request["price"] = "not bounded"
        request["rate"] = rate_text(rate)
        if price.get("at_least"):
            request["at_least"] = f"${price['at_least']}"
    return request


def rate_text(rate) -> str:
    """fal's raw rate, e.g. "$0.30 per second" or "$0.0214 per 1000 tokens"."""
    from decimal import Decimal, InvalidOperation

    unit = str(rate.get("unit") or "").strip() or "unit"
    if re.fullmatch(r"[a-z]+s", unit):
        unit = unit[:-1]
    amount = rate.get("amount")
    try:
        # One text per amount ("0.30" and "0.300" match an approval), cents kept.
        value = Decimal(str(amount)).normalize()
        amount = f"{value.quantize(Decimal('0.01')) if value.as_tuple().exponent > -2 else value:f}"
    except (InvalidOperation, ValueError, TypeError):
        pass
    return f"${amount} per {unit}"


def typical_text(price) -> str:
    """What a run usually costs, e.g. "about $0.0033 per run"; "" when not known."""
    from decimal import ROUND_UP, Decimal

    from app.core.generation_resolver import typical_total

    cost = typical_total(price)
    if cost is None:
        return ""
    # Two significant digits, never rounded down; cents kept.
    places = max(2, 1 - cost.adjusted())
    return f"about ${cost.quantize(Decimal(1).scaleb(-places), rounding=ROUND_UP):f} per run"


def unpriced_question(kind, candidate) -> str:
    price = candidate.price or {}
    why = price.get("detail") or "The total is not known in advance."
    usual = typical_text(price)
    return (f"Run {candidate.model} for this {kind} with no price limit? fal charges {rate_text(price.get('rate') or {})}"
            f"{f', usually {usual}, can be more' if usual else ''}. {why} The total is not bounded.")


async def ask_on_prompt(session_id, profile_id, kind, candidate, prompt):
    """Ask on the regular permission prompt. None when approved, else why not.

    Worded and shaped so a retry of the same request matches this one: an owner
    who approves after sending another message is not asked twice (#523).
    """
    from app.core import permission_handler as handler
    from app.core import provider_agent_approvals

    async def no_origin_socket(_event):
        pass  # permission_handler also broadcasts to the authenticated owner.

    price = candidate.price or {}
    tool_input = spend_request(kind, candidate, prompt)
    amount = tool_input["price"]
    if amount.replace(".", "", 1).isdigit():
        amount = f"{Decimal(amount):.{max(2, len(amount.partition('.')[2]))}f}"  # $0.60, not $0.6
    cost = f"${amount}" if price.get("currency") == "USD" else f"{amount} {price.get('currency') or ''}".strip()
    question = (unpriced_question(kind, candidate) if tool_input["price"] == "not bounded"
                else f"Spend about {cost} in total to generate this {kind} with {candidate.model}?")
    question = " ".join(filter(None, (question, candidate.notice)))
    with ends_with_client():
        decision = await provider_agent_approvals.route_permission({
            "request_id": f"generation-{uuid.uuid4()}",
            "session_id": session_id,
            "profile_id": profile_id or "",
            "tool_name": SPEND_TOOL,
            "tool_input": tool_input,
            "broadcast_func": no_origin_socket,
            "title": question,
            "display_name": "Approve spend",
            "description": question,
            "skip_saved_rules": True,
            "safety_check": True,
        }, handler.permission_handler.request_permission)
    if client_gone():  # "Send now" or Stop ended the call: a yes that came with it buys nothing
        raise asyncio.CancelledError
    if isinstance(decision, handler.PermissionResultAllow):
        return None
    return getattr(decision, "message", "") or "The owner did not approve this spend. Nothing was generated or charged."


class Confirmations:
    async def issue(self, fingerprint):
        token = secrets.token_urlsafe(24)
        await run_sync(self._issue, token, fingerprint)
        return token

    @staticmethod
    def _issue(token, fingerprint):
        with get_db() as conn:
            cursor = conn.cursor()
            # Receipts that expired unused are removed here, so declined
            # confirmations do not accumulate in system_settings.
            cursor.execute("SELECT key, value FROM system_settings WHERE key LIKE %s", (PREFIX + "%",))
            now = time.time()
            for row in cursor.fetchall():
                if row["key"].startswith(PREFIX) and _expired(row["value"], now):
                    cursor.execute("DELETE FROM system_settings WHERE key=%s", (row["key"],))
            cursor.execute("INSERT INTO system_settings (key,value) VALUES (%s,%s)",
                           (PREFIX + token, json.dumps({"fingerprint": fingerprint, "expires": now + TTL})))

    async def consume(self, token, fingerprint):
        stored = await self.take(token)
        return stored is not None and secrets.compare_digest(stored, fingerprint)

    async def take(self, token):
        """The fingerprint ``token`` was issued for, once; None when unknown or expired."""
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32}", token):
            return None
        return await run_sync(self._take, token)

    @staticmethod
    def _take(token):
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM system_settings WHERE key=%s RETURNING value", (PREFIX + token,))
            row = cursor.fetchone()
        data = json.loads(row["value"]) if row else {"expires": 0}
        return data["fingerprint"] if data["expires"] > time.time() else None
